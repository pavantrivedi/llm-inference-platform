"""OpenAI-compatible gateway in front of an Ollama model server.

The gateway owns the concerns a raw model server does not: authentication,
per-client rate limiting, a model allow-list, request limits, error mapping,
and LLM-specific telemetry (latency, time to first token, token counts,
decode throughput). Responses can be returned whole or streamed as
server-sent events in OpenAI's chunk format.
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
from typing import Any, Literal

import anyio
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from .metrics import GatewayMetrics
from .ratelimit import TokenBucketLimiter
from .settings import Settings

logger = logging.getLogger("llm_gateway")


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=32_000)


class StreamOptions(BaseModel):
    include_usage: bool = False


class ChatCompletionRequest(BaseModel):
    model: str | None = None
    messages: list[ChatMessage] = Field(min_length=1, max_length=64)
    max_tokens: int | None = Field(default=None, ge=1)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    stream: bool = False
    stream_options: StreamOptions | None = None


class UpstreamStreamError(Exception):
    """The model server failed after the response had started streaming."""


def _sse(payload: dict[str, Any] | str) -> bytes:
    data = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
    return f"data: {data}\n\n".encode()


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

    def record_success(
        client: str, model: str, elapsed: float, data: dict[str, Any], streamed: bool
    ) -> tuple[int, int]:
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
                    "stream": streamed,
                    "latency_ms": round(elapsed * 1000),
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                }
            )
        )
        return prompt_tokens, completion_tokens

    def check_request(
        body: ChatCompletionRequest, request: Request, model: str, model_label: str
    ) -> tuple[str | None, Response | None]:
        """Run every check that must pass before any work reaches the model server."""
        client = authenticate(request)
        if client is None:
            metrics.requests.labels(model_label, "401").inc()
            return None, _error(401, "Missing or invalid API key", "authentication_error")

        allowed, retry_after = limiter.allow(client)
        if not allowed:
            metrics.rate_limited.inc()
            metrics.requests.labels(model_label, "429").inc()
            return None, _error(
                429,
                "Rate limit exceeded",
                "rate_limit_error",
                headers={"Retry-After": str(max(1, round(retry_after)))},
            )

        if model not in settings.allowed_models:
            metrics.requests.labels(model_label, "400").inc()
            return None, _error(400, f"Model {model!r} is not allowed", "invalid_request_error")

        if body.max_tokens is not None and body.max_tokens > settings.max_tokens_limit:
            metrics.requests.labels(model_label, "400").inc()
            return None, _error(
                400,
                f"max_tokens must be at most {settings.max_tokens_limit}",
                "invalid_request_error",
            )
        return client, None

    @app.post("/v1/chat/completions")
    async def chat_completions(body: ChatCompletionRequest, request: Request) -> Response:
        model = body.model or settings.default_model
        model_label = model if model in settings.allowed_models else "other"

        client, rejection = check_request(body, request, model, model_label)
        if rejection is not None or client is None:
            return rejection  # type: ignore[return-value]

        options: dict[str, float | int] = {
            "num_predict": body.max_tokens or settings.max_tokens_limit
        }
        if body.temperature is not None:
            options["temperature"] = body.temperature
        payload = {
            "model": model,
            "messages": [m.model_dump() for m in body.messages],
            "stream": body.stream,
            "options": options,
        }

        if body.stream:
            include_usage = bool(body.stream_options and body.stream_options.include_usage)
            return await stream_completion(client, model, payload, include_usage)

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

        try:
            data = resp.json()
        except ValueError:
            metrics.upstream_errors.labels("invalid_response").inc()
            metrics.requests.labels(model_label, "502").inc()
            return _error(502, "Model server returned an invalid response", "upstream_error")
        prompt_tokens, completion_tokens = record_success(
            client, model, time.perf_counter() - started, data, streamed=False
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

    async def stream_completion(
        client: str, model: str, payload: dict[str, Any], include_usage: bool
    ) -> Response:
        """Relay Ollama's NDJSON stream as OpenAI-style server-sent events.

        The upstream connection is opened before the response starts, so a model
        server that is down or slow to answer still gets a proper 502/504 JSON
        error. Once bytes have been sent the status code is fixed at 200, so a
        later failure is reported as an error event and the stream ends.
        """
        started = time.perf_counter()
        metrics.inflight.inc()
        upstream_request = app.state.client.build_request("POST", "/api/chat", json=payload)
        try:
            upstream = await app.state.client.send(upstream_request, stream=True)
        except httpx.TimeoutException:
            metrics.inflight.dec()
            metrics.upstream_errors.labels("timeout").inc()
            metrics.requests.labels(model, "504").inc()
            return _error(504, "Model server timed out", "upstream_timeout")
        except httpx.HTTPError:
            metrics.inflight.dec()
            metrics.upstream_errors.labels("unreachable").inc()
            metrics.requests.labels(model, "502").inc()
            return _error(502, "Model server unreachable", "upstream_error")

        if upstream.status_code >= 400:
            await upstream.aclose()
            metrics.inflight.dec()
            metrics.upstream_errors.labels(f"http_{upstream.status_code}").inc()
            metrics.requests.labels(model, "502").inc()
            return _error(502, f"Model server returned {upstream.status_code}", "upstream_error")

        completion_id = f"chatcmpl-{uuid.uuid4().hex}"
        created = int(time.time())

        def chunk(delta: dict[str, str], finish_reason: str | None = None) -> bytes:
            return _sse(
                {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
                }
            )

        async def events() -> AsyncIterator[bytes]:
            final: dict[str, Any] | None = None
            first_token_seen = False
            try:
                yield chunk({"role": "assistant", "content": ""})
                async for line in upstream.aiter_lines():
                    if not line.strip():
                        continue
                    data = json.loads(line)
                    if "error" in data:
                        raise UpstreamStreamError(str(data["error"]))
                    content = data.get("message", {}).get("content", "")
                    if content:
                        if not first_token_seen:
                            first_token_seen = True
                            metrics.time_to_first_token.labels(model).observe(
                                time.perf_counter() - started
                            )
                        yield chunk({"content": content})
                    if data.get("done"):
                        final = data
                        break
                if final is None:
                    raise UpstreamStreamError("stream ended before the model finished")

                finish = "length" if final.get("done_reason") == "length" else "stop"
                yield chunk({}, finish_reason=finish)
                prompt_tokens, completion_tokens = record_success(
                    client, model, time.perf_counter() - started, final, streamed=True
                )
                if include_usage:
                    yield _sse(
                        {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model,
                            "choices": [],
                            "usage": {
                                "prompt_tokens": prompt_tokens,
                                "completion_tokens": completion_tokens,
                                "total_tokens": prompt_tokens + completion_tokens,
                            },
                        }
                    )
                yield _sse("[DONE]")
            except (httpx.HTTPError, ValueError, UpstreamStreamError) as exc:
                reason = "timeout" if isinstance(exc, httpx.TimeoutException) else "stream_broken"
                metrics.upstream_errors.labels(reason).inc()
                metrics.requests.labels(model, "502").inc()
                logger.warning(
                    json.dumps({"event": "stream_error", "client": client, "error": str(exc)})
                )
                yield _sse(
                    {
                        "error": {
                            "message": "Model server failed while streaming",
                            "type": "upstream_error",
                            "code": 502,
                        }
                    }
                )
            finally:
                # Runs on success, on error, and when the client disconnects mid-stream.
                # A disconnect cancels this task, so shield the close or it would be
                # cancelled too and leave the model server generating for nobody.
                metrics.inflight.dec()
                with anyio.CancelScope(shield=True):
                    await upstream.aclose()

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            # Belt and braces: close the upstream even if the generator never ran.
            background=BackgroundTask(upstream.aclose),
        )

    return app


def build_app() -> FastAPI:
    """Entry point for `uvicorn --factory app.main:build_app`."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one structured line per request
    return create_app(Settings.from_env())
