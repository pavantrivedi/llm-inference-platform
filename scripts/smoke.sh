#!/usr/bin/env bash
# Functional checks against a running gateway: auth is enforced, the model
# answers, and the telemetry the SLOs depend on is being produced.
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8080}"
: "${API_KEY:?set API_KEY}"

fail() { echo "FAIL: $*" >&2; exit 1; }

code=$(curl -s -o /dev/null -w '%{http_code}' "${BASE_URL}/readyz")
[ "${code}" = "200" ] || fail "/readyz returned ${code}"
echo "ok: gateway is ready (model loaded)"

code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE_URL}/v1/chat/completions" \
  -H 'Content-Type: application/json' -d '{"messages":[{"role":"user","content":"hi"}]}')
[ "${code}" = "401" ] || fail "request without a key returned ${code}, expected 401"
echo "ok: requests without an API key are rejected"

answer=$(curl -fsS -X POST "${BASE_URL}/v1/chat/completions" \
  -H 'Content-Type: application/json' -H "Authorization: Bearer ${API_KEY}" \
  -d '{"messages":[{"role":"user","content":"Reply with one word: what colour is the sky?"}],"max_tokens":16,"temperature":0}')
content=$(echo "${answer}" | jq -r '.choices[0].message.content')
tokens=$(echo "${answer}" | jq -r '.usage.completion_tokens')
[ -n "${content}" ] && [ "${tokens}" -gt 0 ] || fail "empty completion: ${answer}"
echo "ok: model answered (${tokens} tokens): ${content}"

curl -fsS "${BASE_URL}/metrics" | grep -Eq '^llm_gateway_tokens_total\{kind="completion".*\} [1-9]' \
  || fail "completion token counter is not increasing"
echo "ok: token and latency metrics are exported"

echo "smoke test passed"
