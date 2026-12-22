<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/header-dark.svg">
  <img src="docs/assets/header.svg" alt="llm-inference-platform" width="100%">
</picture>

[![ci](https://github.com/pavantrivedi/llm-inference-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/pavantrivedi/llm-inference-platform/actions/workflows/ci.yml)
[![release](https://img.shields.io/github/v/release/pavantrivedi/llm-inference-platform)](https://github.com/pavantrivedi/llm-inference-platform/releases)
![license](https://img.shields.io/badge/license-MIT-blue)

**Self-hosted LLM inference on Kubernetes, run like a production service.** An open model served by
[Ollama](https://ollama.com) sits behind an **OpenAI-compatible gateway** that adds the things a raw model
server does not have: API keys, per-client rate limits, a model allow-list, request limits, clean error
mapping, and **LLM-specific telemetry** such as tokens per second.

Every push deploys the whole stack to a Kubernetes cluster in CI, **pulls a real model, sends real prompts,
and load-tests it against latency and error-rate thresholds**. If the SLO is missed, the build fails.

```mermaid
flowchart LR
    client([Any OpenAI SDK client]) -->|Bearer key| gw
    subgraph k8s[Kubernetes namespace]
        gw[llm-gateway x2<br/>auth, rate limit, allow-list,<br/>metrics, error mapping] -->|/api/chat| ol[Ollama<br/>model server]
        job[model-pull Job] -->|/api/pull| ol
        ol --- pvc[(model weights<br/>PVC)]
    end
    prom[Prometheus] -->|scrape /metrics| gw
    prom --> rules[SLO alert rules]
```

## Why a gateway

Model servers are built to run models, not to be exposed. Putting one directly on the network leaves out
the controls every other production service gets. The gateway is deliberately small (about 600 lines of
Python) and owns exactly those controls:

| Concern | How it is handled |
| --- | --- |
| Authentication | Bearer API keys mounted from a Kubernetes Secret, compared in constant time. The service refuses to start with no keys. |
| Abuse and cost | Per-client token-bucket rate limit with `Retry-After`; `max_tokens` ceiling; model allow-list. |
| Compatibility | OpenAI `/v1/chat/completions` and `/v1/models`, so existing SDKs work by changing the base URL. |
| Streaming | `stream: true` returns server-sent events in OpenAI's chunk format, with an optional usage chunk (`stream_options.include_usage`). All checks run before the first byte, so rejected requests still get a normal JSON error. A failure mid-stream ends with an error event and is counted; if the client disconnects, the upstream request is closed so the model stops generating for nobody. |
| Failure handling | Upstream timeout becomes `504`, unreachable or failing upstream becomes `502`, always with an OpenAI-style error body. |
| Readiness | `/readyz` is green only when the model server answers **and** the model is loaded, so traffic never reaches a gateway that can only fail. |
| Telemetry | Request rate and status, latency histogram, **time to first token** for streamed requests, prompt and completion token counters, decode throughput (tokens/s), in-flight requests, upstream errors by reason. Structured JSON logs with a hashed client id, never the key. |

## LLM-aware SLOs

Request latency alone is misleading for LLMs, because a long answer is slow by design. The gateway therefore
exports token counts, **decode throughput** and, for streamed requests, **time to first token** (what a
user actually waits for before text appears) next to latency, and `monitoring/gateway.rules.yml` defines:

- `LLMGatewayHighErrorRate`: more than 5% of requests failing for 5 minutes (page). Client errors such as
  `401` and `429` are excluded, because rejecting bad requests is the gateway working correctly.
- `LLMGatewaySlowResponses`: p95 latency above 20 seconds for 10 minutes (ticket).
- `LLMGatewayRateLimitingSpike`: sustained rate limiting, a sign of a runaway client or a limit set too low.

The rules are unit-tested with `promtool`, including a test that floods the gateway with `429`s and proves
the error-rate page stays quiet.

## What CI proves on every push

| Stage | Check |
| --- | --- |
| Unit | `ruff`, 44 `pytest` cases with a **90% coverage gate** (auth, rate limiting, translation, streaming and mid-stream failures, error mapping, probes, metrics) |
| Manifests | `helm lint --strict`, rendered chart validated with `kubeconform` |
| Alerts | `promtool check rules` and `promtool test rules` |
| Image | Built, then scanned with Trivy; fixable HIGH or CRITICAL findings fail the build |
| End to end | kind cluster, chart installed, `qwen2.5:0.5b` pulled, smoke test (auth enforced, real answer, streamed answer ending in `[DONE]`, metrics moving) |
| Load | k6, 4 virtual users for 60s; **fails if p95 > 20s, error rate > 1%, or checks < 99%**. Results are published in the job summary. |
| Release | On a `v*` tag, the image that passed the scan and the end-to-end tests is pushed to GHCR as is, not rebuilt |

## Measured in CI

<a href="https://github.com/pavantrivedi/llm-inference-platform/actions/runs/51136315242/job/157920518683">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/llm-k6-slo-dark.png">
  <img src="docs/assets/llm-k6-slo-light.png" alt="CI log excerpt from k6: all thresholds pass, p95 latency 2.55 s against a 20 s gate, 0 failed requests out of 106." width="100%">
</picture>
</a>

From [a green run](https://github.com/pavantrivedi/llm-inference-platform/actions/runs/51136315242) on a shared, CPU-only
GitHub-hosted runner (`qwen2.5:0.5b`, 4 concurrent clients for 60 seconds, up to 32 tokens per answer). Every push re-measures
this and publishes it in the job summary.

| Metric | Result | Gate |
| --- | --- | --- |
| Requests served | 106 | |
| Error rate | 0% | < 1% |
| Latency, median | 2.28 s | |
| Latency, p95 | 2.55 s | < 20 s |
| Throughput | 1.7 requests/s | |

These numbers show the pipeline and the SLO gate working end to end. They are not a capacity claim: a
GPU node and a larger model change every one of them.

## Run it

Needs `kind`, `kubectl` and `helm`. The chart's default gateway image is the released
`ghcr.io/pavantrivedi/llm-gateway:1.1.0`, which is public, so nothing needs building.

```bash
kind create cluster --name llm

kubectl create namespace llm
kubectl -n llm create secret generic llm-gateway-api-keys --from-literal=keys="$(openssl rand -hex 24)"

helm upgrade --install llm deploy/helm/llm-platform -n llm \
  --set gateway.autoscaling.enabled=false \
  --wait --wait-for-jobs --timeout 25m

kubectl -n llm port-forward svc/llm-gateway 8080:80
```

To try local gateway changes, build the image, `kind load docker-image` it, and add
`--set gateway.image.tag=<your tag> --set gateway.image.pullPolicy=Never`.

Then use any OpenAI client:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8080/v1", api_key="<your key>")
reply = client.chat.completions.create(
    model="qwen2.5:0.5b",
    messages=[{"role": "user", "content": "What is a readiness probe?"}],
    max_tokens=64,
)
print(reply.choices[0].message.content)

# Streaming: tokens arrive as they are generated.
for chunk in client.chat.completions.create(
    model="qwen2.5:0.5b",
    messages=[{"role": "user", "content": "Explain a PodDisruptionBudget."}],
    max_tokens=64,
    stream=True,
):
    if chunk.choices:
        print(chunk.choices[0].delta.content or "", end="", flush=True)
```

Gateway development without Kubernetes:

```bash
cd gateway
pip install -r requirements-dev.txt
pytest                      # unit tests with a fake model server
API_KEYS=dev UPSTREAM_URL=http://localhost:11434 uvicorn --factory app.main:build_app --port 8080
```

## Design decisions and trade-offs

- **Ollama, CPU-first.** It runs anywhere, including CI runners, which is what makes the end-to-end and load
  tests possible. For GPU serving at scale, vLLM or TGI with continuous batching is the next step; the
  gateway's contract stays the same.
- **Plain Job, not a Helm hook, to pull the model.** The gateway's readiness depends on the model. A
  post-install hook would run only after `--wait` succeeded, which never happens. A plain Job with
  `--wait-for-jobs` lets Helm wait for both together.
- **In-memory rate limiting.** Simple and dependency-free, but per replica: with two gateways the effective
  limit is doubled. A shared store such as Redis is the fix when limits must be exact.
- **Non-root everywhere.** Both containers run as UID 10001 with a read-only root filesystem, no
  capabilities and a `RuntimeDefault` seccomp profile. The model server only accepts traffic from the
  gateway and the pull Job (NetworkPolicy).
- **Recreate strategy for the model server.** The weights volume is `ReadWriteOnce`, so a rolling update
  would deadlock on the volume.

## Honest limits

- One model-server replica. Scaling out means a `ReadWriteMany` volume or per-replica weights, plus
  session-agnostic load balancing.
- The k6 load test and its SLO gate cover non-streaming requests. Streaming is covered by the smoke test
  and unit tests, but time to first token has no load-test threshold yet.
- CPU numbers in the CI summary come from a shared GitHub runner and a 0.5B model. They prove the pipeline
  and the SLO gate work, not production capacity.

## Layout

```text
gateway/            FastAPI service, tests, Dockerfile
deploy/helm/        llm-platform chart: gateway, Ollama, model-pull Job, NetworkPolicy, PDB, HPA
loadtest/           k6 scenario with SLO thresholds
monitoring/         recording and alert rules, with promtool unit tests
scripts/smoke.sh    functional checks used by CI
```

## Changelog

[CHANGELOG.md](CHANGELOG.md) records what changed in each release.

## License

MIT
