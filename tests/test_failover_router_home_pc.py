"""Brain calls skip LLMRouter while the operator's home PC answers (2026-12-13).

Regression: with ``LLM_ROUTER_ENABLED`` on, ``failover_chat_completion`` sent
every call to ``LLMRouter``, which only knows an Ollama set by ``OLLAMA_BASE``
and never the operator's home-PC record. A task's planning call therefore went
to NVIDIA alone ("All 1 brain provider attempt(s) failed: nvidia HTTP 429")
while the PC was on and idle. The legacy chain puts that PC first.
"""
from __future__ import annotations

import pytest

from packages.ai import failover_client as fc


@pytest.fixture()
def _router_on(monkeypatch):
    monkeypatch.setattr(fc, "_router_enabled", lambda: True)
    called: list[dict] = []

    async def _via_router(payload, timeout_sec):
        called.append(payload)
        return "routed"

    import packages.llm.compat as compat
    monkeypatch.setattr(compat, "failover_chat_completion_via_router", _via_router)
    return called


def _pc(monkeypatch, brain):
    import services.operator_brain_live as live

    async def _live():
        return brain

    monkeypatch.setattr(live, "live_operator_brain", _live)


async def test_live_home_pc_bypasses_the_router(monkeypatch, _router_on):
    _pc(monkeypatch, {"base_url": "https://pc.example/v1"})
    assert await fc._try_router({"model": "qwen3.6:35b-a3b"}, 60.0) is None
    assert _router_on == []


async def test_router_still_serves_when_the_pc_is_off(monkeypatch, _router_on):
    _pc(monkeypatch, None)
    assert await fc._try_router({"model": "m"}, 60.0) == "routed"
    assert len(_router_on) == 1


async def test_a_failed_pc_check_keeps_the_router(monkeypatch, _router_on):
    import services.operator_brain_live as live

    async def _boom():
        raise RuntimeError("probe broke")

    monkeypatch.setattr(live, "live_operator_brain", _boom)
    assert await fc._try_router({"model": "m"}, 60.0) == "routed"


async def test_live_pc_is_first_in_the_legacy_chain(monkeypatch):
    """The chain the bypass falls to picks the operator's PC before NVIDIA."""
    from services import brain_failover as bf

    monkeypatch.setattr(
        "services.operator_brain_provider.operator_local_brain",
        lambda: {"provider_id": "ollama-local", "name": "Home PC",
                 "base_url": "https://pc.example/v1", "api_key": "test-key",
                 "default_model": "qwen3.6:35b-a3b"},
    )
    monkeypatch.setenv("NVIDIA_API_KEY", "test-nv-key")
    monkeypatch.setattr(bf, "disabled_providers", lambda force=False: {})
    fm = bf.BrainFailoverManager()
    first = fm.next_provider(requested_model="qwen3.6:35b-a3b")
    assert first is not None and first.id == "ollama"
    assert "pc.example" in first.base_url
    after = fm.next_provider(exclude={"ollama"}, requested_model="qwen3.6:35b-a3b")
    assert after is not None and after.id != "ollama"
    # An agent asking for NVIDIA's default model still gets the PC first, on the
    # PC's own model; NVIDIA follows.
    nv = "nvidia/nemotron-3-ultra-550b-a55b"
    first = fm.next_provider(requested_model=nv)
    assert first.id == "ollama" and fm.resolve_model(first, nv) == "qwen3.6:35b-a3b"
    assert fm.next_provider(exclude={"ollama"}, requested_model=nv).id == "nvidia"
