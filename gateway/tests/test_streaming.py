import json

import httpx
from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import Settings

KEY = "test-key-123"
AUTH = {"Authorization": f"Bearer {KEY}"}
MODEL = "qwen2.5:0.5b"


def ndjson(*lines: dict) -> bytes:
    return b"".join(json.dumps(line).encode() + b"\n" for line in lines)


def token(text: str) -> dict:
    return {"model": MODEL, "message": {"role": "assistant", "content": text}, "done": False}


def done(reason: str = "stop") -> dict:
    return {
        "model": MODEL,
        "message": {"role": "assistant", "content": ""},
        "done": True,
        "done_reason": reason,
        "prompt_eval_count": 12,
        "eval_count": 3,
        "eval_duration": 150_000_000,  # 3 tokens in 0.15 s
    }


class TrackedStream(httpx.AsyncByteStream):
    """Streams the given chunks, optionally fails part-way, and records closing."""

    def __init__(self, chunks: list[bytes], fail_with: Exception | None = None) -> None:
        self.chunks = chunks
        self.fail_with = fail_with
        self.closed = False

    async def __aiter__(self):
        for c in self.chunks:
            yield c
        if self.fail_with is not None:
            raise self.fail_with

    async def aclose(self) -> None:
        self.closed = True


def streaming_upstream(stream: TrackedStream, captured: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.append(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "application/x-ndjson"}, stream=stream)

    return handler


def make_client(handler, **settings_overrides) -> TestClient:
    settings = Settings(api_keys=(KEY,), **settings_overrides)
    return TestClient(create_app(settings, transport=httpx.MockTransport(handler)))


def stream_chat(client: TestClient, headers=AUTH, **body):
    payload = {"messages": [{"role": "user", "content": "Say hi"}], "stream": True, **body}
    return client.post("/v1/chat/completions", json=payload, headers=headers)


def events(resp: httpx.Response) -> list:
    """Parse an SSE body into decoded JSON events, keeping [DONE] as a string."""
    out = []
    for line in resp.text.splitlines():
        if not line.startswith("data: "):
            continue
        data = line[len("data: ") :]
        out.append(data if data == "[DONE]" else json.loads(data))
    return out


# --- happy path ------------------------------------------------------------


def test_stream_emits_openai_chunks_then_done():
    upstream = TrackedStream([ndjson(token("Hel"), token("lo"), token("!"), done())])
    captured: list = []
    resp = stream_chat(make_client(streaming_upstream(upstream, captured)), max_tokens=16)

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    ev = events(resp)

    assert ev[-1] == "[DONE]"
    chunks = ev[:-1]
    assert all(c["object"] == "chat.completion.chunk" for c in chunks)
    assert len({c["id"] for c in chunks}) == 1  # one id for the whole completion
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    assert text == "Hello!"
    assert chunks[-1]["choices"][0] == {"index": 0, "delta": {}, "finish_reason": "stop"}
    assert all(c["choices"][0]["finish_reason"] is None for c in chunks[:-1])

    assert captured[0]["stream"] is True
    assert captured[0]["options"]["num_predict"] == 16
    assert upstream.closed


def test_usage_chunk_when_requested():
    upstream = TrackedStream([ndjson(token("Hi"), done())])
    resp = stream_chat(
        make_client(streaming_upstream(upstream)), stream_options={"include_usage": True}
    )
    ev = events(resp)
    usage = ev[-2]
    assert usage["choices"] == []
    assert usage["usage"] == {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}
    assert ev[-1] == "[DONE]"


def test_no_usage_chunk_by_default():
    upstream = TrackedStream([ndjson(token("Hi"), done())])
    ev = events(stream_chat(make_client(streaming_upstream(upstream))))
    assert not any(isinstance(e, dict) and "usage" in e for e in ev)


def test_length_finish_reason_is_mapped():
    upstream = TrackedStream([ndjson(token("a"), done("length"))])
    ev = events(stream_chat(make_client(streaming_upstream(upstream))))
    assert ev[-2]["choices"][0]["finish_reason"] == "length"


def test_metrics_after_stream_including_time_to_first_token():
    upstream = TrackedStream([ndjson(token("Hi"), token(" there"), done())])
    client = make_client(streaming_upstream(upstream))
    stream_chat(client)
    text = client.get("/metrics").text

    assert f'llm_gateway_requests_total{{model="{MODEL}",status="200"}} 1.0' in text
    assert f'llm_gateway_tokens_total{{kind="completion",model="{MODEL}"}} 3.0' in text
    assert f'llm_gateway_time_to_first_token_seconds_count{{model="{MODEL}"}} 1.0' in text
    # 3 tokens in 0.15 s is 20 tokens/s.
    bucket = f'llm_gateway_generation_tokens_per_second_bucket{{le="20.0",model="{MODEL}"}} 1.0'
    assert bucket in text
    assert "llm_gateway_inflight_requests 0.0" in text


def test_blank_lines_from_upstream_are_ignored():
    upstream = TrackedStream([b"\n", ndjson(token("ok")), b"\n\n", ndjson(done())])
    ev = events(stream_chat(make_client(streaming_upstream(upstream))))
    assert ev[-1] == "[DONE]"


# --- checks still run before streaming -------------------------------------


def unused_upstream(request: httpx.Request) -> httpx.Response:
    raise AssertionError("the model server must not be called")


def test_stream_requires_api_key():
    resp = stream_chat(make_client(unused_upstream), headers={})
    assert resp.status_code == 401
    assert resp.json()["error"]["type"] == "authentication_error"


def test_stream_respects_model_allow_list():
    resp = stream_chat(make_client(unused_upstream), model="some-70b-model")
    assert resp.status_code == 400


def test_stream_respects_max_tokens_limit():
    resp = stream_chat(make_client(unused_upstream, max_tokens_limit=8), max_tokens=9)
    assert resp.status_code == 400


def test_stream_is_rate_limited():
    upstream = TrackedStream([ndjson(token("Hi"), done())])
    client = make_client(streaming_upstream(upstream), rate_limit_rpm=1)
    assert stream_chat(client).status_code == 200
    blocked = stream_chat(client)
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers


# --- failures before the first byte: proper HTTP errors --------------------


def test_timeout_before_streaming_is_504_json():
    def handler(request):
        raise httpx.ConnectTimeout("slow", request=request)

    client = make_client(handler)
    resp = stream_chat(client)
    assert resp.status_code == 504
    assert resp.json()["error"]["type"] == "upstream_timeout"
    assert "llm_gateway_inflight_requests 0.0" in client.get("/metrics").text


def test_unreachable_before_streaming_is_502_json():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    assert stream_chat(make_client(handler)).status_code == 502


def test_upstream_http_error_before_streaming_is_502_json():
    client = make_client(lambda request: httpx.Response(500, json={"error": "boom"}))
    resp = stream_chat(client)
    assert resp.status_code == 502
    assert "returned 500" in resp.json()["error"]["message"]
    assert "llm_gateway_inflight_requests 0.0" in client.get("/metrics").text


# --- failures after streaming began: error event, stream ends --------------


def assert_ends_with_error_event(resp: httpx.Response) -> None:
    ev = events(resp)
    assert resp.status_code == 200  # headers were already sent
    assert "[DONE]" not in ev
    assert ev[-1]["error"]["type"] == "upstream_error"


def test_connection_lost_mid_stream():
    upstream = TrackedStream([ndjson(token("Hel"))], fail_with=httpx.ReadError("connection reset"))
    client = make_client(streaming_upstream(upstream))
    resp = stream_chat(client)

    assert_ends_with_error_event(resp)
    assert upstream.closed
    text = client.get("/metrics").text
    assert 'llm_gateway_upstream_errors_total{reason="stream_broken"} 1.0' in text
    assert f'llm_gateway_requests_total{{model="{MODEL}",status="502"}} 1.0' in text
    assert "llm_gateway_inflight_requests 0.0" in text


def test_read_timeout_mid_stream_is_counted_as_timeout():
    upstream = TrackedStream([ndjson(token("Hel"))], fail_with=httpx.ReadTimeout("stalled"))
    client = make_client(streaming_upstream(upstream))
    assert_ends_with_error_event(stream_chat(client))
    text = client.get("/metrics").text
    assert 'llm_gateway_upstream_errors_total{reason="timeout"} 1.0' in text


def test_model_server_error_line_mid_stream():
    upstream = TrackedStream([ndjson(token("a"), {"error": "model crashed"})])
    assert_ends_with_error_event(stream_chat(make_client(streaming_upstream(upstream))))


def test_stream_that_ends_without_done_is_an_error():
    upstream = TrackedStream([ndjson(token("a"), token("b"))])
    assert_ends_with_error_event(stream_chat(make_client(streaming_upstream(upstream))))


def test_malformed_line_is_an_error():
    upstream = TrackedStream([ndjson(token("a")), b"{not json\n"])
    assert_ends_with_error_event(stream_chat(make_client(streaming_upstream(upstream))))
