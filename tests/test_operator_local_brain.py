"""The operator's default self-hosted provider joins the task brain's failover chain.

Regression (2026-12-13): the home PC registered in the dashboard as the default
provider was absent from ``services.brain_failover``'s env-built chain, so tasks
failed with "All brain providers exhausted" while the PC was idle. An offline
ngrok tunnel also read as a missing model there and could switch the PC off.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from services import brain_failover, operator_brain_provider as obp

_TUNNEL = "https://home-pc.ngrok-free.dev/v1"
_HOME = {
    "provider_id": "ollama-local", "name": "Home PC", "type": "ollama",
    "base_url": _TUNNEL, "api_key": "k-home", "default_model": "qwen3.6:35b-a3b",
    "is_default": True,
}


def test_select_picks_the_default_tunnel_record():
    chosen = obp._select([_HOME])
    assert chosen == {
        "provider_id": "ollama-local", "name": "Home PC", "base_url": _TUNNEL,
        "api_key": "k-home", "default_model": "qwen3.6:35b-a3b",
    }


@pytest.mark.parametrize("record", [
    {**_HOME, "is_default": False},
    {**_HOME, "enabled": False},
    {**_HOME, "type": "anthropic"},
    {**_HOME, "base_url": ""},
    {"provider_id": "nvidia-nim", "type": "openai-compatible", "is_default": True,
     "base_url": "https://integrate.api.nvidia.com", "api_key": "nv"},
    # Unrecognised public gateways are cloud providers, not the operator's PC.
    {"provider_id": "Aerolink", "type": "openai-compatible", "is_default": True,
     "base_url": "https://capi.aerolink.lat/", "api_key": "a"},
    {"provider_id": "openrouter", "type": "openai-compatible", "is_default": True,
     "base_url": "https://openrouter.ai/api/v1", "api_key": "o"},
    # A tunnel brand inside someone else's hostname is not a tunnel.
    {"provider_id": "fake", "type": "openai-compatible", "is_default": True,
     "base_url": "https://ngrok.evil-gateway.com/v1", "api_key": "f"},
])
def test_select_ignores_cloud_and_non_default_records(record):
    assert obp._select([record]) is None


@pytest.mark.parametrize("base_url", [
    "https://abc.ngrok-free.dev/v1", "http://192.168.1.20:8000/v1",
    "http://127.0.0.1:8000/v1", "https://pc.tail1234.ts.net/v1",
])
def test_select_accepts_openai_compatible_records_on_this_machine_lan_or_tunnel(base_url):
    record = {**_HOME, "type": "openai-compatible", "base_url": base_url}
    assert obp._select([record])["base_url"] == base_url.rstrip("/")


@pytest.fixture()
def fresh_chain(monkeypatch):
    brain_failover.reset_failover_manager()
    monkeypatch.setenv("NVIDIA_API_KEY", "nv-test")
    monkeypatch.setattr(brain_failover, "disabled_providers", lambda force=False: {})
    yield brain_failover.get_failover_manager()
    brain_failover.reset_failover_manager()


def test_operator_brain_is_tried_before_free_cloud_providers(monkeypatch, fresh_chain):
    monkeypatch.setattr(obp, "operator_local_brain", lambda: obp._select([_HOME]))
    first = fresh_chain.next_provider()
    assert first.id == "ollama"
    assert (first.base_url, first.api_key, first.default_model) == (
        _TUNNEL, "k-home", "qwen3.6:35b-a3b")
    assert first.preferred and first.models == ["qwen3.6:35b-a3b"]


def test_without_operator_brain_free_providers_still_lead(monkeypatch, fresh_chain):
    monkeypatch.setattr(obp, "operator_local_brain", lambda: None)
    first = fresh_chain.next_provider()
    assert first.tier == "free"
    ollama = fresh_chain.get_provider("ollama")
    assert ollama is not None and not ollama.preferred


def test_offline_tunnel_fails_over_without_benching_the_model(monkeypatch):
    from packages.ai import failover_client as fc
    import packages.ai.router  # noqa: F401 - import before httpx is patched
    from packages.security.bedrock_guard import install_bedrock_http_guard

    install_bedrock_http_guard()  # wraps the real AsyncClient, not the stub below

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, *a, **k):
            return httpx.Response(404, headers={"Ngrok-Error-Code": "ERR_NGROK_3200"},
                                  text="endpoint offline")

    dead: list[tuple] = []
    disabled: list[str] = []
    failures: list[str] = []
    monkeypatch.setattr(fc.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(fc, "_auto_disable", lambda pid, why: disabled.append(pid))
    monkeypatch.setattr(fc, "_provider_keys", lambda p: [])
    monkeypatch.setattr("packages.ai.model_discovery.mark_dead",
                        lambda *a, **k: dead.append(a))
    fm = SimpleNamespace(record_failure=lambda pid, kind, *a: failures.append(kind),
                         resolve_model=lambda provider, model: model or "m")
    provider = SimpleNamespace(id="ollama", kind="openai", type="openai-compatible",
                               api_key="k-home", base_url=_TUNNEL, models=["qwen3.6:35b-a3b"])
    result, error = asyncio.run(fc._try_provider(
        provider, {"model": "qwen3.6:35b-a3b", "messages": []}, fm, [], 5.0,
        fc._Budget(3, 60.0)))
    assert result is None and "offline" in error
    assert failures == ["network_error"] and dead == [] and disabled == []


def _call_home_pc(monkeypatch, response, *, served=(), dead=()):
    """One ``_try_provider`` call to the operator's PC; returns what was sent and recorded."""
    from packages.ai import failover_client as fc
    import packages.ai.model_discovery as discovery
    import packages.ai.router  # noqa: F401 - import before httpx is patched
    from packages.security.bedrock_guard import install_bedrock_http_guard

    install_bedrock_http_guard()  # wraps the real AsyncClient, not the stub below
    seen = SimpleNamespace(sent=[], dead=[], disabled=[], failures=[])

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, *a, **k):
            seen.sent.append(k["json"]["model"])
            return response

    monkeypatch.setattr(fc.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(fc, "_auto_disable", lambda pid, why: seen.disabled.append(pid))
    monkeypatch.setattr(fc, "_provider_keys", lambda p: [])
    monkeypatch.setattr(discovery, "mark_dead", lambda *a, **k: seen.dead.append(a))
    monkeypatch.setattr(discovery, "cached_models", lambda pid: list(served))
    monkeypatch.setattr(discovery, "dead_models", lambda pid: set(dead))
    fm = SimpleNamespace(
        record_failure=lambda pid, kind, *a: seen.failures.append((kind, *a)),
        record_success=lambda *a, **k: None,
        resolve_model=lambda provider, model: model)
    provider = SimpleNamespace(
        id="ollama", kind="openai", type="openai-compatible", api_key="k-home",
        base_url=_TUNNEL, models=["qwen4:35b"], default_model="qwen4:35b", preferred=True)
    seen.result, seen.error = asyncio.run(fc._try_provider(
        provider, {"model": "nvidia/other", "messages": []}, fm, [], 5.0,
        fc._Budget(6, 60.0)))
    return seen


def test_a_404_from_the_home_pc_neither_benches_nor_walks_its_aliases(monkeypatch):
    """2026-12-22: after a reboot Ollama 404'd qwen4 once while loading; the model was
    benched for 30 min and every call then tried ids the PC only aliases."""
    seen = _call_home_pc(
        monkeypatch, httpx.Response(404, text="model 'qwen4:35b' not found"),
        served=["claude-opus-4-8", "gemma4:27b", "qwen4:35b"])
    assert seen.result is None and "not ready" in seen.error
    assert seen.sent == ["qwen4:35b"]
    assert seen.dead == [] and seen.disabled == []
    assert seen.failures == [("model_not_ready", 503)]


def test_the_home_pc_is_always_sent_the_operators_model(monkeypatch):
    ok = httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})
    seen = _call_home_pc(monkeypatch, ok, served=["gemma4:27b"], dead=["qwen4:35b"])
    assert seen.sent == ["qwen4:35b"] and seen.result.text == "hi"


def test_operator_brain_read_is_not_done_on_the_event_loop(monkeypatch):
    obp.reset_cache()
    reads: list[str] = []
    monkeypatch.setattr(obp, "_read_records", lambda: reads.append("read") or [_HOME])
    monkeypatch.setattr(obp, "_refresh_in_background", lambda: reads.append("background"))

    async def _on_loop():
        return obp.operator_local_brain()

    assert asyncio.run(_on_loop()) is None
    assert reads == ["background"]
    obp.reset_cache()


def test_a_mongo_outage_keeps_the_last_known_operator_brain(monkeypatch):
    obp.reset_cache()
    monkeypatch.setattr(obp, "_read_records", lambda: [_HOME])
    assert obp._refresh()["base_url"] == _TUNNEL
    monkeypatch.setattr(obp, "_read_records", lambda: None)
    assert obp._refresh()["base_url"] == _TUNNEL
    monkeypatch.setattr(obp, "_read_records", lambda: [])
    assert obp._refresh() is None
    obp.reset_cache()
