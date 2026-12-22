"""A home PC that is up but lacks its model must not eat the fallback budget.

Regression (2026-12-22): Ollama restarted without Qwen4's files. The probe only
asked whether Ollama answered, so work still went to the PC; its 404 benched Qwen4
for 30 minutes and sent the chain through the proxy's whole catalogue
(``deepseek-r1:671b``, ``claude-3-opus``...), none of which the PC has.
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import httpx
import pytest

from packages.ai import failover_client as fc
from packages.ai import model_discovery as md
from services import operator_brain_live as live

QWEN = "qwen4:35b-a3b-q4_K_M"
PC = {"provider_id": "ollama-local", "name": "Home PC", "base_url": "https://pc.ngrok-free.dev/v1",
      "api_key": "test-key", "default_model": QWEN}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    md.reset_cache()
    live.reset_probe()
    monkeypatch.setattr(live, "operator_local_brain", lambda: dict(PC))
    yield
    md.reset_cache()
    live.reset_probe()


def _pc(**over):
    return SimpleNamespace(**{"id": "ollama", "preferred": True, "pinned_model": True, "default_model": QWEN,
                              "models": [QWEN], **over})


def test_the_pc_is_only_asked_for_its_own_model():
    md._remember("ollama", ["deepseek-r1:671b", "claude-3-opus-20240229", QWEN])
    md.mark_dead("ollama", QWEN, ttl_sec=1800, strike=False)
    md.record_attempted("ollama", [QWEN])
    assert fc._models_to_try(_pc(), "llama3.3:70b") == [QWEN]


def test_a_cloud_provider_still_expands_to_what_its_key_serves():
    md._remember("nvidia", ["served-a", "served-b"])
    cloud = SimpleNamespace(id="nvidia", preferred=False, default_model="gone", models=["gone"])
    assert fc._models_to_try(cloud, "gone") == ["served-a", "served-b"]


def test_a_pc_without_a_configured_model_still_discovers():
    """A blank default_model leaves discovery as the only way to find a servable id."""
    md._remember("ollama", ["my-vllm-model"])
    pc = _pc(pinned_model=False, default_model="preset", models=["preset"])
    assert fc._models_to_try(pc, "preset") == ["my-vllm-model"]


@pytest.mark.parametrize("default_model, pinned", [(QWEN, True), ("", False)])
def test_the_registry_pins_only_a_model_the_operator_set(monkeypatch, default_model, pinned):
    from services import brain_failover as bf

    monkeypatch.setattr("services.operator_brain_provider.operator_local_brain",
                        lambda: {**PC, "default_model": default_model})
    fm = bf.BrainFailoverManager()
    for _ in range(2):  # first build, then the rebuild that keeps health
        fm._last_registry_build = 0.0
        assert next(p for p in fm.get_providers() if p.id == "ollama").pinned_model is pinned


async def test_a_missing_model_costs_one_attempt_and_is_not_benched(monkeypatch):
    import packages.ai.router  # noqa: F401 - import before httpx is patched
    from packages.security.bedrock_guard import install_bedrock_http_guard
    from services import brain_failover as bf

    install_bedrock_http_guard()
    asked: list[str] = []
    real = httpx.AsyncClient

    def _missing(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(404, json={"error": f"model '{QWEN}' not found"})

    class _Client(real):
        def __init__(self, *a, **kw):
            super().__init__(*a, **{**kw, "transport": httpx.MockTransport(_missing)})

    monkeypatch.setattr("services.operator_brain_provider.operator_local_brain", lambda: dict(PC))
    monkeypatch.setattr(bf, "disabled_providers", lambda force=False: {})
    monkeypatch.setattr("packages.ai.inference_policy.permits", lambda *a, **k: True)
    disabled: list[str] = []
    monkeypatch.setattr(fc, "_auto_disable", lambda pid, reason: disabled.append(pid))
    monkeypatch.setattr(fc.httpx, "AsyncClient", _Client)
    fm = bf.BrainFailoverManager()
    provider = next(p for p in fm.get_providers() if p.id == "ollama")

    result, error = await fc._try_provider(
        provider, {"model": QWEN, "messages": []}, fm, [], 120.0, fc._Budget(6, 180.0))

    assert result is None and QWEN in error
    assert asked == ["/v1/chat/completions"]  # no listing, no second model
    assert md.dead_models("ollama") == set() and disabled == []
    resting = fm.next_provider(requested_model=QWEN)
    assert resting is None or resting.id != "ollama"
    clock = time.time
    monkeypatch.setattr(bf.time, "time", lambda: clock() + 15)
    back = fm.next_provider(requested_model=QWEN)  # a repaired PC is chosen again within seconds
    assert back is not None and back.id == "ollama"


def _tags(monkeypatch, body):
    import packages.ai.router  # noqa: F401 - import before httpx is patched
    from packages.security.bedrock_guard import install_bedrock_http_guard

    install_bedrock_http_guard()
    real = httpx.AsyncClient

    class _Client(real):
        def __init__(self, *a, **kw):
            transport = httpx.MockTransport(lambda r: httpx.Response(200, json=body))
            super().__init__(*a, **{**kw, "transport": transport})

    monkeypatch.setattr(live.httpx, "AsyncClient", _Client)


@pytest.mark.parametrize("body, serving", [
    ({"models": []}, False),
    ({"models": [{"name": "qwen2.5-coder:7b"}]}, False),
    ({"models": [{"name": QWEN}]}, True),
    ({"models": [{"model": QWEN}]}, True),
    ({"status": "ok"}, True),  # not an Ollama listing: no evidence either way
    ([], True),
])
async def test_the_probe_checks_the_model_is_installed(monkeypatch, body, serving):
    _tags(monkeypatch, body)
    assert (await live.live_operator_brain() is not None) is serving
    assert live.local_brain_serving() is serving


@pytest.mark.parametrize("model, listed, serving", [
    ("qwen4", ["qwen4:latest"], True),
    ("qwen3.6-35b", ["qwen3.6:35b"], True),  # an alias the operator's proxy resolves
    ("qwen3.6-35b", [], False),
    (QWEN.upper(), [QWEN], True),
])
async def test_untagged_names_and_case(monkeypatch, model, listed, serving):
    monkeypatch.setattr(live, "operator_local_brain", lambda: {**PC, "default_model": model})
    _tags(monkeypatch, {"models": [{"name": n} for n in listed]})
    assert (await live.live_operator_brain() is not None) is serving


async def test_changing_the_model_at_the_same_url_probes_again(monkeypatch):
    """A cached verdict about one model must not answer for another."""
    brain = {**PC, "default_model": QWEN}
    monkeypatch.setattr(live, "operator_local_brain", lambda: dict(brain))
    _tags(monkeypatch, {"models": [{"name": QWEN}]})
    assert await live.live_operator_brain() is not None and live.local_brain_serving()

    brain["default_model"] = "missing:7b"
    assert live.local_brain_serving() is False
    assert await live.live_operator_brain() is None

    brain["default_model"] = QWEN
    assert await live.live_operator_brain() is not None and live.local_brain_serving()
