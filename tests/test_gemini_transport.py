"""Gemini calls refused for their location are retried over IPv4 and IPv6."""
from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from packages.ai import gemini_transport as gt

URL = "https://generativelanguage.googleapis.com/v1beta/models/m:generateContent"
REFUSED = {"error": {"code": 400, "message": "User location is not supported for the API use.",
                     "status": "FAILED_PRECONDITION"}}
_FAMILY = {None: "default", **{address: family for family, address in gt._LOCAL_ADDRESS.items()}}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    gt.reset_gemini_transport()
    monkeypatch.setattr(gt, "getproxies", lambda: {})
    yield
    gt.reset_gemini_transport()


@pytest.fixture
def network(monkeypatch):
    """Scripted network: ``answers[family]`` is a (status, body) pair or an exception."""
    class Net:
        answers: dict = {}
        calls: list = []
        bodies: list = []
        connect: list = []

    net = Net()
    net.calls, net.bodies, net.connect = [], [], []

    class Fake(httpx.AsyncBaseTransport):
        def __init__(self, local_address=None, **_):
            self.family = _FAMILY[local_address]

        async def handle_async_request(self, request):
            net.calls.append(self.family)
            net.bodies.append(await request.aread())
            net.connect.append(request.extensions["timeout"]["connect"])
            answer = net.answers[self.family]
            if isinstance(answer, Exception):
                raise answer
            return httpx.Response(answer[0], stream=httpx.ByteStream(json.dumps(answer[1]).encode()))

    monkeypatch.setattr(gt.httpx, "AsyncHTTPTransport", Fake)
    return net


async def _post() -> httpx.Response:
    async with httpx.AsyncClient(timeout=30, **gt.gemini_client_options(URL)) as client:
        return await client.post(URL, json={"q": "hi"}, headers={"x-goog-api-key": "secret-value"})


async def test_the_family_google_accepts_is_used_and_remembered(network, caplog):
    network.answers = {"default": (400, REFUSED), "ipv4": (400, REFUSED), "ipv6": (200, {"ok": 1})}
    with caplog.at_level(logging.WARNING, logger="qwen-proxy"):
        first = await _post()
        second = await _post()
    assert (first.status_code, second.status_code) == (200, 200)
    assert first.json() == {"ok": 1}
    assert network.calls == ["default", "ipv4", "ipv6", "ipv6"]
    assert set(network.bodies) == {b'{"q":"hi"}'}
    assert network.connect == [30, 5, 5, 30]
    assert "ipv6 works" in caplog.text
    assert "secret-value" not in caplog.text


async def test_no_ipv6_leaves_the_original_refusal_and_stops_retrying(network, caplog):
    network.answers = {"default": (400, REFUSED), "ipv4": (400, REFUSED),
                       "ipv6": httpx.ConnectError("no route")}
    with caplog.at_level(logging.WARNING, logger="qwen-proxy"):
        first = await _post()
        second = await _post()
    assert first.status_code == second.status_code == 400
    assert first.json() == REFUSED
    assert network.calls == ["default", "ipv4", "ipv6", "default"]
    assert "ipv4: refused, ipv6: ConnectError" in caplog.text


async def test_retries_resume_after_the_pause(network, monkeypatch):
    network.answers = {"default": (400, REFUSED), "ipv4": (400, REFUSED), "ipv6": (400, REFUSED)}
    await _post()
    monkeypatch.setattr(gt, "_no_retry_before", 0.0)
    network.answers["ipv4"] = (200, {})
    assert (await _post()).status_code == 200


async def test_a_remembered_family_that_is_refused_later_is_replaced(network, monkeypatch):
    monkeypatch.setattr(gt, "_working", "ipv6")
    network.answers = {"ipv6": (400, REFUSED), "ipv4": (200, {})}
    assert (await _post()).status_code == 200
    assert network.calls == ["ipv6", "ipv4"]
    assert gt._working == "ipv4"


@pytest.mark.parametrize("answer", [(200, {}), (400, {"error": {"message": "API key not valid"}}), (429, {})])
async def test_other_answers_are_sent_once(network, answer):
    network.answers = {"default": answer}
    response = await _post()
    assert (response.status_code, response.json()) == answer
    assert network.calls == ["default"]


async def test_a_streamed_answer_still_streams(network):
    network.answers = {"default": (400, REFUSED), "ipv4": (200, {"chunk": 1}), "ipv6": (200, {})}
    async with httpx.AsyncClient(mounts=gt.gemini_mounts()) as client:
        async with client.stream("POST", URL, json={}) as response:
            assert b"".join([c async for c in response.aiter_bytes()]) == b'{"chunk": 1}'


async def test_a_streamed_refusal_can_still_be_read(network):
    network.answers = {f: (400, REFUSED) for f in ("default", "ipv4", "ipv6")}
    async with httpx.AsyncClient(mounts=gt.gemini_mounts()) as client:
        async with client.stream("POST", URL, json={}) as response:
            assert json.loads(await response.aread()) == REFUSED


@pytest.mark.parametrize("url", [
    "https://integrate.api.nvidia.com/v1/chat/completions", "http://localhost:11434",
    "https://generativelanguage.googleapis.com.evil.example/v1", "",
])
def test_other_hosts_are_untouched(url):
    assert gt.gemini_client_options(url) == {}


def test_a_configured_proxy_is_not_bypassed(monkeypatch):
    monkeypatch.setattr(gt, "getproxies", lambda: {"https": "http://proxy:3128"})
    assert gt.gemini_client_options(URL) == {}


async def test_the_shared_router_client_routes_only_gemini():
    from packages.llm.router import LLMRouter

    router = LLMRouter()
    client = await router._http()
    try:
        assert isinstance(client._transport_for_url(httpx.URL(URL)), gt.GeminiTransport)
        other = client._transport_for_url(httpx.URL("https://api.groq.com/openai/v1"))
        assert not isinstance(other, gt.GeminiTransport)
    finally:
        await client.aclose()


async def test_a_real_connection_is_bound_to_ipv4():
    peers: list[str] = []

    async def answer(reader, writer):
        peers.append(writer.get_extra_info("peername")[0])
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    transport = gt.GeminiTransport()._transport("ipv4")
    async with server, httpx.AsyncClient(transport=transport) as client:
        assert (await client.get(f"http://localhost:{port}/")).text == "ok"
    assert peers == ["127.0.0.1"]


_CHAT = {"choices": [{"message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
_OPENAI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"


async def _via_live_check():
    from services.brain_liveness import _probe_openai_compat

    return (await _probe_openai_compat("google", "gemini-2.5-flash", _OPENAI_BASE, "k", 30, 0.0)).live


async def _via_provider_router():
    from packages.ai.router import ProviderConfig, ProviderRouter

    config = ProviderConfig("google", "openai-compatible", _OPENAI_BASE, "k", "gemini-2.5-flash")
    payload = {"model": "gemini-2.5-flash", "messages": [{"role": "user", "content": "hi"}]}
    return (await ProviderRouter([config])._post_chat(config, payload)).status_code == 200


async def _via_saved_provider():
    from backend.llm_providers import LlmProviderConfig, chat_completion_text

    config = LlmProviderConfig("openai-compatible", _OPENAI_BASE, "k", "gemini-2.5-flash")
    text = await chat_completion_text(
        config, messages=[{"role": "user", "content": "hi"}], model=None, temperature=0, retries=0)
    return text == "hello"


async def _via_failover():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from packages.ai import failover_client as fc

    provider = SimpleNamespace(id="google", base_url=_OPENAI_BASE, api_key="k", preferred=False,
                               default_model="gemini-2.5-flash", type="openai-compatible", models=[])
    result, _ = await fc._try_provider(
        provider, {"model": "gemini-2.5-flash", "messages": [{"role": "user", "content": "hi"}]},
        MagicMock(resolve_model=lambda *a, **k: "gemini-2.5-flash"), [], 30, fc._Budget(3, 60))
    return result is not None and result.text == "hello"


@pytest.mark.parametrize("call", [_via_live_check, _via_provider_router, _via_saved_provider, _via_failover])
async def test_every_gemini_caller_gets_the_retry(network, call):
    network.answers = {"default": (400, REFUSED), "ipv4": (400, REFUSED), "ipv6": (200, _CHAT)}
    assert await call()
    assert network.calls == ["default", "ipv4", "ipv6"]


async def test_a_slow_answer_on_a_retry_is_not_reported_as_a_refusal(network):
    network.answers = {"default": (400, REFUSED), "ipv4": httpx.ReadTimeout("slow"), "ipv6": (200, {})}
    with pytest.raises(httpx.ReadTimeout):
        await _post()
    assert network.calls == ["default", "ipv4"], "a request Google received must not be sent again"
    assert gt._no_retry_before == 0.0


async def test_a_failed_retry_keeps_the_family_another_request_proved(network, monkeypatch):
    network.answers = {"default": (400, REFUSED), "ipv4": (400, REFUSED), "ipv6": (400, REFUSED)}
    refused = gt._location_refused

    async def another_request_succeeds_meanwhile(response):
        if network.calls[-1] == "ipv6":
            gt._working = "ipv4"
        return await refused(response)

    monkeypatch.setattr(gt, "_location_refused", another_request_succeeds_meanwhile)
    assert (await _post()).status_code == 400
    assert gt._working == "ipv4"
    assert gt._no_retry_before == 0.0


@pytest.mark.parametrize("error", [httpx.ConnectError("no route"), httpx.ConnectTimeout("hang")])
async def test_a_remembered_family_that_stops_connecting_is_dropped(network, monkeypatch, error):
    monkeypatch.setattr(gt, "_working", "ipv6")
    network.answers = {"ipv6": error, "default": (200, {})}
    assert (await _post()).status_code == 200
    assert network.calls == ["ipv6", "default"]
    assert gt._working is None


async def test_a_connection_failure_on_the_default_route_is_reported(network):
    network.answers = {"default": httpx.ConnectError("offline")}
    with pytest.raises(httpx.ConnectError):
        await _post()
    assert network.calls == ["default"]
