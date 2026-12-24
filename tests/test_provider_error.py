from __future__ import annotations

import asyncio
import json
import re
import time
from types import SimpleNamespace

import httpx
import pytest

from services import brain_liveness
from services.provider_error import MAX_MESSAGE_CHARS, key_refused, provider_message


def _body(message: str) -> str:
    return json.dumps({"error": {"message": message}})


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('[{"error": {"message": "Please pass a valid API key"}}]', "Please pass a valid API key"),
        ('{"error": "no credit"}', "no credit"),
        ('{"errors": [{"message": "Authentication error"}]}', "Authentication error"),
        ('{"message": "Payment required"}', "Payment required"),
        ('{"status": 401, "title": "Unauthorized", "detail": "Bad token"}', "Bad token"),
        ("<html>secret page</html>", ""),
        ("", ""),
        ("[]", ""),
        ("[" * 50_000, ""),
        ('{"error": {"message": 5}}', ""),
    ],
)
def test_reads_the_sentence_from_each_error_shape(body, expected):
    assert provider_message(body) == expected


@pytest.mark.parametrize(
    "secret",
    [
        "AQ.Ab8RNabcdefghijk-qemg",
        "AIzaSyA1234567890abcdefghijklmnopqrstu",
        "sk-proj-abc***wxyz",
        "nvapi-abcDEF123456",
        "0123456789abcdef0123456789abcdef",
        "https://tunnel.example.dev/v1?key=abc",
        "owner@example.com",
        "Bearer short1",
        "f47ac10b-58cc-4372-a567-0e02b2c3d479",
        "aB3dE-fG7hI_jK1lMnOpQrStUvWxYz0123456789",
        "abcd1234efgh.IjKlMnOpQrStUv",
        "hf_abcdefghij",
        "SK-abcdefgh",
        "key_sk-abcdefgh",
        "3f9a1b2c****c1d2",
        "my-tunnel-abc.trycloudflare.com",
        "10.1.2.3:11434",
    ],
)
def test_never_repeats_anything_that_identifies_a_key_or_account(secret):
    shown = provider_message(_body(f"Refused for {secret} today"))
    assert secret not in shown and shown.startswith("Refused for ") and shown.endswith("] today")


def test_the_configured_key_is_hidden_whatever_it_looks_like():
    assert provider_message(_body("Key plain-word is wrong"), "plain-word") == "Key [hidden] is wrong"


def test_model_ids_stay_readable_and_long_text_is_cut():
    text = "Model nvidia/nemotron-3-ultra-550b-a55b is overloaded"
    assert provider_message(_body(text), model="nvidia/nemotron-3-ultra-550b-a55b") == text
    assert len(provider_message(_body("word " * 200))) <= MAX_MESSAGE_CHARS


@pytest.mark.parametrize(
    ("message", "refused"),
    [
        ("Please pass a valid API key", True),
        ("API key not valid. Please pass a valid API key.", True),
        ("Invalid Auth key.", True),
        ("API key expired. Please renew the API key.", True),
        ("User location is not supported for the API use.", False),
        ("Invalid value for temperature", False),
        ("The API key you provided is invalid", True),
        ("You sent a valid API key but the request body is malformed", False),
        ("Your api key is valid, but parameter temperature is invalid", False),
        ("api_key: field not found in request body", False),
        ("", False),
    ],
)
def test_key_refused(message, refused):
    assert key_refused(message) is refused


@pytest.mark.parametrize("model", ["a", "-", ".", "o3", "gpt-4o", "gpt-4o-mini", ""])
def test_the_model_id_never_exposes_the_text_around_it(model):
    secrets = [
        "https://h.example/gpt-4o-mini?user=bob&token=abc123",
        "f47ac10b-58cc-4372-a567-0e02b2c3d479",
        "aB3dEo3fGgpt-4o-miniKq7Zx9LmNo",
        "gpt-4o-mini.tunnel.example.com",
        "owner@example.com",
    ]
    for secret in secrets:
        shown = provider_message(_body(f"Refused {secret} now"), model=model)
        assert re.fullmatch(r"Refused \[\w+\] now", shown), (model, secret, shown)


def test_a_cut_never_leaves_part_of_a_token():
    text = "see https://h.example/" + "x" * 1950 + " id f47ac10b-58cc-4372-a567-0e02b2c3d479"
    assert "f47ac10b" not in provider_message(_body(text))


def test_bold_text_is_not_a_masked_key():
    assert provider_message(_body("**Error**: try later")) == "**Error**: try later"


def test_half_a_character_pair_cannot_break_the_response():
    shown = provider_message('{"error": {"message": "bad \\ud800 value"}}')
    assert shown.encode("utf-8") and shown.startswith("bad ")


@pytest.mark.parametrize("unit", ["a.", "a-", "sk-", "a@", "1"])
def test_hostile_text_is_read_quickly(unit):
    start = time.perf_counter()
    provider_message(_body(unit * 9_000))
    assert time.perf_counter() - start < 0.5


def test_ollama_timeout_is_a_timeout(monkeypatch):
    async def get(_self, _url, **_kw):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    result = asyncio.run(brain_liveness.probe_model_liveness("ollama", "m", base_url="https://o.example"))
    assert result.timed_out is True


def _probe(monkeypatch, answer):
    async def post(_self, url, **_kw):
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(400, json=answer, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setenv("GROQ_API_KEY", "test-key-value")
    return asyncio.run(brain_liveness.probe_model_liveness("groq", "m", base_url="https://g.example/v1"))


def test_probe_carries_the_redacted_sentence(monkeypatch):
    result = _probe(monkeypatch, {"error": {"message": "test-key-value has no access"}})
    assert result.provider_message == "[hidden] has no access" and result.timed_out is False


def test_probe_marks_a_timeout(monkeypatch):
    result = _probe(monkeypatch, httpx.ReadTimeout("slow"))
    assert result.timed_out is True and result.live is False


def test_probe_now_names_the_http_status():
    from packages.llm.health import HealthTracker
    from packages.llm.router import LLMRouter

    class _Refusing:
        id = "groq"
        config = SimpleNamespace(key_env=[], tier="free", kind="openai", base_url="https://g.example/v1", id="groq")

        async def health(self, **_kw):
            return {"healthy": False, "status": 400, "latency_ms": 3}

    async def _client():
        return None

    router = LLMRouter.__new__(LLMRouter)
    router._providers = {"groq": _Refusing()}
    router._http = _client
    router._health = HealthTracker()
    asyncio.run(router.health_check("groq"))
    assert router._health.snapshot()[0]["last_error"] == "HTTP 400"
