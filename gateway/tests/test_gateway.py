import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import Settings

KEY = "test-key-123"
AUTH = {"Authorization": f"Bearer {KEY}"}
MODEL = "qwen2.5:0.5b"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def ollama_handler(captured: list | None = None, **overrides):
    """A fake Ollama that answers /api/chat and /api/tags."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": MODEL}]})
        if request.url.path == "/api/chat":
            if captured is not None:
                captured.append(json.loads(request.content))
            body = {
                "model": MODEL,
                "message": {"role": "assistant", "content": "Hello there."},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 12,
                "eval_count": 8,
                "eval_duration": 400_000_000,  # 0.4 s -> 20 tokens/s
            }
            body.update(overrides)
            return httpx.Response(200, json=body)
        return httpx.Response(404)

    return handler


def make_client(handler=None, clock=None, **settings_overrides) -> TestClient:
    settings = Settings(api_keys=(KEY,), **settings_overrides)
    app = create_app(
        settings,
        transport=httpx.MockTransport(handler or ollama_handler()),
        clock=clock or FakeClock(),
    )
    return TestClient(app)


def chat(client: TestClient, headers=AUTH, **body):
    payload = {"messages": [{"role": "user", "content": "Say hello"}], **body}
    return client.post("/v1/chat/completions", json=payload, headers=headers)


# --- configuration ---------------------------------------------------------


def test_refuses_to_start_without_keys():
    with pytest.raises(ValueError, match="No API keys"):
        Settings()


def test_auth_can_be_disabled_explicitly():
    assert Settings(auth_disabled=True).auth_disabled


def test_default_model_must_be_allowed():
    with pytest.raises(ValueError, match="not in ALLOWED_MODELS"):
        Settings(api_keys=(KEY,), default_model="llama3", allowed_models=(MODEL,))


def test_settings_from_env_reads_key_file(tmp_path):
    keys = tmp_path / "keys"
    keys.write_text("alpha\nbeta, gamma\n")
    s = Settings.from_env({"API_KEYS_FILE": str(keys), "UPSTREAM_URL": "http://x:1/"})
    assert s.api_keys == ("alpha", "beta", "gamma")
    assert s.upstream_url == "http://x:1"
    assert s.allowed_models == (s.default_model,)


# --- authentication --------------------------------------------------------


def test_missing_key_is_rejected():
    resp = chat(make_client(), headers={})
    assert resp.status_code == 401
    assert resp.json()["error"]["type"] == "authentication_error"


def test_wrong_key_is_rejected():
    resp = chat(make_client(), headers={"Authorization": "Bearer nope"})
    assert resp.status_code == 401


def test_models_endpoint_requires_key():
    client = make_client()
    assert client.get("/v1/models").status_code == 401
    assert client.get("/v1/models", headers=AUTH).json()["data"][0]["id"] == MODEL


# --- happy path ------------------------------------------------------------


def test_chat_completion_is_translated_to_openai_shape():
    captured: list = []
    client = make_client(ollama_handler(captured))
    resp = chat(client, max_tokens=32, temperature=0.2)

    assert resp.status_code == 200
    body = resp.json()
    assert body["object"] == "chat.completion"
    assert body["model"] == MODEL
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "Hello there."}
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"] == {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}

    sent = captured[0]
    assert sent["stream"] is False
    assert sent["model"] == MODEL
    assert sent["options"] == {"num_predict": 32, "temperature": 0.2}


def test_length_finish_reason_is_mapped():
    client = make_client(ollama_handler(done_reason="length"))
    assert chat(client).json()["choices"][0]["finish_reason"] == "length"


def test_metrics_record_tokens_and_throughput():
    client = make_client()
    chat(client)
    text = client.get("/metrics").text
    assert f'llm_gateway_requests_total{{model="{MODEL}",status="200"}} 1.0' in text
    assert f'llm_gateway_tokens_total{{kind="completion",model="{MODEL}"}} 8.0' in text
    # 8 tokens in 0.4 s is 20 tokens/s, which lands in the le=20 bucket.
    bucket = f'llm_gateway_generation_tokens_per_second_bucket{{le="20.0",model="{MODEL}"}} 1.0'
    assert bucket in text


# --- request limits --------------------------------------------------------


def test_model_outside_allow_list_is_rejected():
    resp = chat(make_client(), model="some-70b-model")
    assert resp.status_code == 400
    assert "not allowed" in resp.json()["error"]["message"]


def test_max_tokens_above_limit_is_rejected():
    resp = chat(make_client(max_tokens_limit=64), max_tokens=65)
    assert resp.status_code == 400


def test_empty_messages_fail_validation():
    client = make_client()
    resp = client.post("/v1/chat/completions", json={"messages": []}, headers=AUTH)
    assert resp.status_code == 422


def test_rate_limit_blocks_then_refills():
    clock = FakeClock()
    client = make_client(clock=clock, rate_limit_rpm=2)

    assert chat(client).status_code == 200
    assert chat(client).status_code == 200
    blocked = chat(client)
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1

    clock.now += 30  # 2 rpm refills one request every 30 s
    assert chat(client).status_code == 200


def test_rate_limit_is_per_client():
    clock = FakeClock()
    settings = Settings(api_keys=(KEY, "other-key"), rate_limit_rpm=1)
    client = TestClient(
        create_app(settings, transport=httpx.MockTransport(ollama_handler()), clock=clock)
    )
    assert chat(client).status_code == 200
    assert chat(client).status_code == 429
    assert chat(client, headers={"Authorization": "Bearer other-key"}).status_code == 200


# --- upstream failures -----------------------------------------------------


def test_upstream_timeout_maps_to_504():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    resp = chat(make_client(handler))
    assert resp.status_code == 504
    assert resp.json()["error"]["type"] == "upstream_timeout"


def test_upstream_unreachable_maps_to_502():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    assert chat(make_client(handler)).status_code == 502


def test_upstream_http_error_maps_to_502():
    resp = chat(make_client(lambda request: httpx.Response(500, json={"error": "boom"})))
    assert resp.status_code == 502
    assert "returned 500" in resp.json()["error"]["message"]


# --- probes ----------------------------------------------------------------


def test_healthz_is_always_ok():
    assert make_client().get("/healthz").status_code == 200


def test_readyz_requires_model_loaded():
    assert make_client().get("/readyz").status_code == 200

    empty = make_client(lambda request: httpx.Response(200, json={"models": []}))
    resp = empty.get("/readyz")
    assert resp.status_code == 503
    assert "not loaded" in resp.json()["status"]


def test_readyz_fails_when_upstream_down():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    assert make_client(handler).get("/readyz").status_code == 503


def test_invalid_upstream_body_maps_to_502():
    client = make_client(lambda request: httpx.Response(200, content=b"not json"))
    resp = chat(client)
    assert resp.status_code == 502
    assert "invalid response" in resp.json()["error"]["message"]
    assert (
        'llm_gateway_upstream_errors_total{reason="invalid_response"} 1.0'
        in client.get("/metrics").text
    )
