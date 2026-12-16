"""Prometheus metrics, kept on a per-app registry so tests stay isolated."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram


class GatewayMetrics:
    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry = registry or CollectorRegistry()

        self.requests = Counter(
            "llm_gateway_requests_total",
            "Chat completion requests by model and HTTP status.",
            ["model", "status"],
            registry=self.registry,
        )
        self.duration = Histogram(
            "llm_gateway_request_duration_seconds",
            "End-to-end latency of successful chat completions.",
            ["model"],
            buckets=(0.25, 0.5, 1, 2, 4, 8, 16, 32, 64, 128),
            registry=self.registry,
        )
        self.tokens = Counter(
            "llm_gateway_tokens_total",
            "Tokens processed, split into prompt and completion.",
            ["model", "kind"],
            registry=self.registry,
        )
        self.tokens_per_second = Histogram(
            "llm_gateway_generation_tokens_per_second",
            "Decode throughput reported by the model server for each request.",
            ["model"],
            buckets=(1, 2, 5, 10, 20, 40, 80, 160, 320),
            registry=self.registry,
        )
        self.time_to_first_token = Histogram(
            "llm_gateway_time_to_first_token_seconds",
            "Time from accepting a streamed request to sending its first content token.",
            ["model"],
            buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 30),
            registry=self.registry,
        )
        self.rate_limited = Counter(
            "llm_gateway_rate_limited_total",
            "Requests rejected by the per-client rate limiter.",
            registry=self.registry,
        )
        self.upstream_errors = Counter(
            "llm_gateway_upstream_errors_total",
            "Failed calls to the model server, by reason.",
            ["reason"],
            registry=self.registry,
        )
        self.inflight = Gauge(
            "llm_gateway_inflight_requests",
            "Chat completions currently being served.",
            registry=self.registry,
        )
