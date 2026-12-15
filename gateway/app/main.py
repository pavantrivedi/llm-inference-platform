"""OpenAI-compatible gateway in front of an Ollama model server.

The gateway owns the concerns a raw model server does not: authentication,
per-client rate limiting, a model allow-list, request limits, error mapping,
and LLM-specific telemetry (latency, token counts, decode throughput).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Literal

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from .metrics import GatewayMetrics
from .ratelimit import TokenBucketLimiter
from .settings import Settings

logger = logging.getLogger("llm_gateway")


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=32_000)


class ChatCompletionRequest(BaseModel):
    model: str | None = None
    messages: list[ChatMessage] = Field(min_length=1, max_length=64)
    max_tokens: int | None = Field(default=None, ge=1)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)


def _error(status: int, message: str, err_type: str, headers: dict[str, str] | None = None):
    body = {"error": {"message": message, "type": err_type, "code": status}}
    return JSONResponse(status_code=status, content=body, headers=headers)


def _client_id(key: str) -> str:
    """Stable, non-reversible identifier for logs and rate limiting."""
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def create_app(
    settings: Settings,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> FastAPI:
    metrics = GatewayMetrics()
    limiter = TokenBucketLimiter(settings.rate_limit_rpm, clock=clock)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        await app.state.client.aclose()

    app = FastAPI(title="llm-gateway", version="1.0.0", lifespan=lifespan, docs_url=None)
    app.state.client = httpx.AsyncClient(
        base_url=settings.upstream_url,
        transport=transport,
        timeout=httpx.Timeout(settings.upstream_timeout_seconds, connect=5.0),
    )
    app.state.metrics = metrics

    def authenticate(request: Request) -> str | None:
        """Return the caller's client id, or None if the key is missing or wrong."""
        if settings.auth_disabled:
            return "anonymous"
        header = request.headers.get("authorization", "")
        scheme, _, presented = header.partition(" ")
        if scheme.lower() != "bearer" or not presented:
            return None
        # Compare against every key in constant time so timing leaks nothing.
        matched = False
        for key in settings.api_keys:
            matched |= hmac.compare_digest(presented.encode(), key.encode())
        return _client_id(presented) if matched else None

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> Response:
        """Ready only when the model server answers and the default model is loaded."""
        try:
            resp = await app.state.client.get("/api/tags", timeout=3.0)
            resp.raise_for_status()
            names = {m.get("name") for m in resp.json().get("models", [])}
        except (httpx.HTTPError, ValueError):
            return JSONResponse(status_code=503, content={"status": "upstream unavailable"})
        if settings.default_model not in names:
            return JSONResponse(
                status_code=503,
                content={"status": f"model {settings.default_model} not loaded yet"},
            )
        return JSONResponse(content={"status": "ready"})

    @app.get("/metrics")
    async def prometheus_metrics() -> Response:
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.get("/v1/models")
    async def list_models(request: Request) -> Response:
        if authenticate(request) is None:
            return _error(401, "Missing or invalid API key", "authentication_error")
        data = [{"id": m, "object": "model", "owned_by": "local"} for m in settings.allowed_models]
        return JSONResponse(content={"object": "list", "data": data})

    @app.post("/v1/chat/completions")
    async def chat_completions(body: ChatCompletionRequest, request: Request) -> Response:
        model = body.model or settings.default_model
        model_label = model if model in settings.allowed_models else "other"

        client = authenticate(request)
        if client is None:
            metrics.requests.labels(model_label, "401").inc()
            return _error(401, "Missing or invalid API key", "authentication_error")

        allowed, retry_after = limiter.allow(client)
        if not allowed:
            metrics.rate_limited.inc()
            metrics.requests.labels(model_label, "429").inc()
            return _error(
                429,
                "Rate limit exceeded",
                "rate_limit_error",
                headers={"Retry-After": str(max(1, round(retry_after)))},
            )

        if model not in settings.allowed_models:
            metrics.requests.labels(model_label, "400").inc()
            return _error(400, f"Model {model!r} is not allowed", "invalid_request_error")

        if body.max_tokens is not None and body.max_tokens > settings.max_tokens_limit:
            metrics.requests.labels(model_label, "400").inc()
            return _error(
                400,
                f"max_tokens must be at most {settings.max_tokens_limit}",
                "invalid_request_error",
            )

        options: dict[str, float | int] = {
            "num_predict": body.max_tokens or settings.max_tokens_limit
        }
        if body.temperature is not None:
            options["temperature"] = body.temperature
        payload = {
            "model": model,
            "messages": [m.model_dump() for m in body.messages],
            "stream": False,
            "options": options,
        }

        started = time.perf_counter()
        metrics.inflight.inc()
        try:
            resp = await app.state.client.post("/api/chat", json=payload)
        except httpx.TimeoutException:
            metrics.upstream_errors.labels("timeout").inc()
            metrics.requests.labels(model_label, "504").inc()
            return _error(504, "Model server timed out", "upstream_timeout")
        except httpx.HTTPError:
            metrics.upstream_errors.labels("unreachable").inc()
            metrics.requests.labels(model_label, "502").inc()
            return _error(502, "Model server unreachable", "upstream_error")
        finally:
            metrics.inflight.dec()

        if resp.status_code >= 400:
            metrics.upstream_errors.labels(f"http_{resp.status_code}").inc()
            metrics.requests.labels(model_label, "502").inc()
            return _error(502, f"Model server returned {resp.status_code}", "upstream_error")

        data = resp.json()
        elapsed = time.perf_counter() - started
        prompt_tokens = int(data.get("prompt_eval_count") or 0)
        completion_tokens = int(data.get("eval_count") or 0)
        eval_ns = int(data.get("eval_duration") or 0)

        metrics.requests.labels(model, "200").inc()
        metrics.duration.labels(model).observe(elapsed)
        metrics.tokens.labels(model, "prompt").inc(prompt_tokens)
        metrics.tokens.labels(model, "completion").inc(completion_tokens)
        if completion_tokens and eval_ns:
            metrics.tokens_per_second.labels(model).observe(completion_tokens / (eval_ns / 1e9))

        logger.info(
            json.dumps(
                {
                    "event": "chat_completion",
                    "client": client,
                    "model": model,
                    "latency_ms": round(elapsed * 1000),
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                }
            )
        )

        finish = "length" if data.get("done_reason") == "length" else "stop"
        return JSONResponse(
            content={
                "id": f"chatcmpl-{uuid.uuid4().hex}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": data.get("message", {}).get("content", ""),
                        },
                        "finish_reason": finish,
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            }
        )

    return app


def build_app() -> FastAPI:
    """Entry point for `uvicorn --factory app.main:build_app`."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one structured line per request
    return create_app(Settings.from_env())
