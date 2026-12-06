"""The proxy's /v1 surface, driven by the official OpenAI Python SDK.

Drift from the OpenAI wire format only shows up when a real client parses the
response, so these tests point ``openai.OpenAI`` at the in-process proxy (no
network) and assert what the SDK sees. Also covers the OpenAI error envelope
and the repair of CP1252 JSON bodies sent by Windows PowerShell 5.
"""

from __future__ import annotations

import json

import httpx
import pytest

from packages.gateway import openai_errors
from packages.gateway.body_encoding import repair_json_body
from tests.gateway_support import (  # noqa: F401 — fixtures
    chat_body,
    clear_dependency_overrides,
    gateway_env,
    json_response,
    make_client,
)

openai = pytest.importorskip("openai")

_SSE = (
    b'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"test-model",'
    b'"choices":[{"index":0,"delta":{"role":"assistant","content":"hel"},"finish_reason":null}]}\n\n'
    b'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"test-model",'
    b'"choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)


def _upstream(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/api/tags"):
        return httpx.Response(200, json={"models": [{"name": "test-model"}]})
    if json.loads(request.content or b"{}").get("stream"):
        return httpx.Response(200, content=_SSE, headers={"content-type": "text/event-stream"})
    return json_response()


def _sdk(gateway_env):
    client, upstream, _ = make_client(gateway_env, _upstream)
    sdk = openai.OpenAI(api_key="test-key", base_url="http://testserver/v1", http_client=client, max_retries=0)
    return sdk, upstream


def test_sdk_lists_models(gateway_env):
    sdk, _ = _sdk(gateway_env)
    ids = [m.id for m in sdk.models.list().data]
    assert "test-model" in ids


def test_sdk_chat_completion(gateway_env):
    sdk, upstream = _sdk(gateway_env)
    resp = sdk.chat.completions.create(model="test-model", messages=[{"role": "user", "content": "hi"}])
    assert resp.choices[0].message.content == "hello"
    assert resp.usage.total_tokens == 12
    assert upstream.bodies()[-1]["messages"][0]["content"] == "hi"


def test_sdk_streaming_chat_completion(gateway_env):
    sdk, _ = _sdk(gateway_env)
    stream = sdk.chat.completions.create(
        model="test-model", messages=[{"role": "user", "content": "hi"}], stream=True
    )
    text = "".join(c.choices[0].delta.content or "" for c in stream if c.choices)
    assert text == "hello"


def test_sdk_error_carries_openai_envelope(gateway_env):
    """A backend that cannot be reached surfaces as an SDK APIStatusError whose
    message is the generic text — not the connection error's internals."""

    def refuse(_r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("secret-host.internal:11434 refused")

    client, _, _ = make_client(gateway_env, refuse)
    sdk = openai.OpenAI(api_key="k", base_url="http://testserver/v1", http_client=client, max_retries=0)
    with pytest.raises(openai.APIStatusError) as caught:
        sdk.chat.completions.create(model="test-model", messages=[{"role": "user", "content": "hi"}])
    err = caught.value
    assert err.status_code == 503
    assert err.body["message"] == "LLM backend unreachable"
    assert err.body["type"] == "api_error"
    assert "secret-host" not in json.dumps(err.response.json())


def test_v1_error_keeps_detail_for_existing_clients(gateway_env):
    client, _, _ = make_client(gateway_env)
    r = client.post("/v1/chat/completions", content=b"[1, 2]", headers={"content-type": "application/json"})
    assert r.status_code == 400
    body = r.json()
    assert body["detail"] == "JSON body must be an object"
    assert body["error"] == {
        "message": "JSON body must be an object",
        "type": "invalid_request_error",
        "param": None,
        "code": None,
    }


def test_non_v1_errors_keep_fastapi_shape(gateway_env):
    client, _, _ = make_client(gateway_env)
    r = client.get("/definitely-not-a-route")
    assert r.status_code == 404
    assert r.json() == {"detail": "Not Found"}


@pytest.mark.parametrize(
    "status, expected",
    [(400, "invalid_request_error"), (401, "authentication_error"), (429, "rate_limit_error"), (502, "api_error")],
)
def test_error_type_mapping(status, expected):
    assert openai_errors.error_type(status) == expected


def test_powershell_cp1252_body_is_repaired(gateway_env):
    client, upstream, _ = make_client(gateway_env)
    raw = json.dumps(chat_body("café crème"), ensure_ascii=False).encode("cp1252")
    r = client.post("/v1/chat/completions", content=raw, headers={"content-type": "application/json"})
    assert r.status_code == 200
    assert upstream.bodies()[-1]["messages"][0]["content"] == "café crème"


def test_valid_utf8_body_is_untouched():
    assert repair_json_body(json.dumps({"t": "tiếng Việt"}, ensure_ascii=False).encode("utf-8")) is None


def test_undecodable_non_json_body_is_left_alone():
    assert repair_json_body(b"\xff\xfe not json") is None


def test_v1_validation_error_gets_envelope():
    """A 422 from request validation on /v1 also carries the envelope."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    openai_errors.install(app)

    @app.get("/v1/probe")
    async def probe(n: int) -> dict[str, int]:
        return {"n": n}

    @app.get("/api/probe")
    async def api_probe(n: int) -> dict[str, int]:
        return {"n": n}

    client = TestClient(app)
    body = client.get("/v1/probe", params={"n": "x"}).json()
    assert body["error"]["type"] == "invalid_request_error"
    assert body["detail"][0]["loc"] == ["query", "n"]
    assert "error" not in client.get("/api/probe", params={"n": "x"}).json()
