"""tests/test_north_mini_code.py — optional North Mini Code override.

Covers the optional coding-model override while the local Brain role preset
remains the agency default:

  1. Registered in the router registry (both the Ollama id and the OpenRouter
     free-tier alias) so the proxy can route / serve / health-check it.
  2. It does NOT displace the existing heaviest-tier default coder in
     ``best_model_for`` (no proxy-routing regression).
  3. It remains an Ollama failover candidate and is absent from the retired
     OpenRouter alias, without replacing the local Brain role preset.
  4. ``resolve_coding_model_preference`` returns North only when the flag is on
     AND the active provider can serve it (else ``None`` → normal brain runs),
     which is what keeps NVIDIA-only production untouched.
  5. The InternalAgentAdapter (the path Hermes runs through) consults the
     resolver, and the Hermes adapter still declares the full Hermes-OS
     capability set.
"""
from __future__ import annotations

import pathlib

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

OLLAMA_ID = "north-mini-code-1.0"
# OpenRouter stopped serving this id on 2026-12-05 (404), so it was removed.
OPENROUTER_ID = "cohere/north-mini-code:free"


# ── 1. Router registry ─────────────────────────────────────────────────────


def test_north_registered_in_router_registry():
    from router.registry import get_registry

    reg = get_registry()
    assert OLLAMA_ID in reg, f"{OLLAMA_ID!r} missing from router registry"
    cap = reg[OLLAMA_ID]
    assert cap.type == "coder"
    assert cap.context_window == 262144
    for strength in ("code_generation", "code_debugging", "tool_use", "long_context"):
        assert strength in cap.strengths
    assert OPENROUTER_ID not in reg, "retired OpenRouter North alias is back"


def test_north_does_not_displace_default_coder():
    """North is cost_tier=2, so it must not become the ``best_model_for``
    pick for the code categories (which return the heaviest-tier coder).
    Guards against a silent proxy-routing regression for external harnesses."""
    from router.registry import best_model_for, get_registry

    reg = get_registry()
    for category in ("code_generation", "code_debugging", "code_review", "tool_use"):
        chosen = best_model_for(category, reg)
        assert chosen not in (OLLAMA_ID, OPENROUTER_ID), (
            f"North unexpectedly won best_model_for({category!r}) = {chosen!r}"
        )
        assert reg[chosen].cost_tier == 3


# ── 2. Catalog presets + candidates ────────────────────────────────────────


def test_ollama_role_preset_uses_qwen4():
    from packages.ai.brain_config import PROVIDER_PRESETS

    assert PROVIDER_PRESETS["ollama"]["executor"] == "qwen4:35b-a3b-q4_K_M"
    assert PROVIDER_PRESETS["ollama"]["judge"] != PROVIDER_PRESETS["ollama"]["executor"]


def test_north_in_ollama_candidates_and_retired_from_openrouter():
    from packages.ai.brain_config import PROVIDER_CANDIDATES

    assert OLLAMA_ID in PROVIDER_CANDIDATES["ollama"]
    assert OPENROUTER_ID not in PROVIDER_CANDIDATES["openrouter"]


def test_openrouter_executor_preset_is_not_the_retired_north_id():
    from packages.ai.brain_config import PROVIDER_PRESETS

    assert PROVIDER_PRESETS["openrouter"]["executor"] != OPENROUTER_ID
    # The free model that answered live on 2026-12-23; the old default was paid.
    assert PROVIDER_PRESETS["openrouter"]["executor"] == "nvidia/nemotron-3-ultra-550b-a55b:free"


# ── 3. Provider mapping + resolver ──────────────────────────────────────────


def test_north_mini_code_model_for_maps_only_serving_providers():
    from packages.ai.brain_config import north_mini_code_model_for

    assert north_mini_code_model_for("ollama") == OLLAMA_ID
    assert north_mini_code_model_for("Ollama") == OLLAMA_ID  # case-insensitive
    for other in ("openrouter", "OpenRouter", "nvidia", "cerebras", "groq", "anthropic", "", None):
        assert north_mini_code_model_for(other) is None


def test_resolve_coding_pref_prefers_north_when_enabled(monkeypatch):
    import packages.ai.brain_config as bc

    monkeypatch.setattr(bc, "is_north_mini_code_default", lambda: True)
    assert bc.resolve_coding_model_preference("ollama") == OLLAMA_ID
    # OpenRouter no longer serves North → None → normal brain runs.
    assert bc.resolve_coding_model_preference("openrouter") is None
    # NVIDIA-only production: no North available → None → normal brain runs.
    assert bc.resolve_coding_model_preference("nvidia") is None


def test_resolve_coding_pref_none_when_flag_disabled(monkeypatch):
    import packages.ai.brain_config as bc

    monkeypatch.setattr(bc, "is_north_mini_code_default", lambda: False)
    assert bc.resolve_coding_model_preference("ollama") is None
    assert bc.resolve_coding_model_preference("openrouter") is None


def test_flag_default_is_off(monkeypatch):
    """North remains an explicit option; Ollama agent runs default to Brain settings."""
    from packages.config.settings import Settings

    monkeypatch.delenv("NORTH_MINI_CODE_DEFAULT", raising=False)
    assert Settings().is_north_mini_code_default is False


# ── 4. Wiring — InternalAgentAdapter + Hermes ───────────────────────────────


def test_internal_agent_consults_coding_resolver():
    """The agency/Hermes execution path defaults to North via the resolver."""
    src = (REPO_ROOT / "runtimes" / "adapters" / "internal_agent.py").read_text(encoding="utf-8")
    assert "resolve_coding_model_preference" in src


def test_hermes_declares_full_capability_set():
    """Hermes must be able to run the agency with the full Hermes-OS capacity
    set — the mechanism that guarantees 'Hermes runs the agency'."""
    pytest.importorskip("httpx")
    from runtimes.adapters.hermes import HermesAdapter
    from runtimes.base import RuntimeCapability as C

    caps = HermesAdapter.CAPABILITIES
    required = (
        C.CODE_GENERATION,
        C.TOOL_USE,
        C.SHELL_EXEC,
        C.AGENT_DELEGATION,
        C.SCHEDULED_TASKS,
        C.MEMORY_SESSIONS,
        C.MCP_CONNECTIVITY,
        C.AUTONOMOUS_LOOP,
        C.FILE_READ_WRITE,
    )
    for cap in required:
        assert cap in caps, f"Hermes missing capability {cap!r}"


# ── 5. Interleaved thinking (OLLAMA_REASONING_EFFORT) ───────────────────────


def test_reasoning_effort_noop_for_non_ollama(monkeypatch):
    import packages.ai.router as router

    monkeypatch.setattr(router, "_ollama_reasoning_effort", lambda: "high")
    payload = {"model": "z-ai/glm-5.2", "messages": []}
    out = router.with_ollama_reasoning_effort(payload, is_ollama=False)
    assert out is payload  # same object — non-Ollama providers untouched
    assert "reasoning_effort" not in out


def test_reasoning_effort_noop_when_unset(monkeypatch):
    import packages.ai.router as router

    monkeypatch.setattr(router, "_ollama_reasoning_effort", lambda: "")
    payload = {"model": OLLAMA_ID, "messages": []}
    out = router.with_ollama_reasoning_effort(payload, is_ollama=True)
    assert out is payload  # default (unset) → byte-for-byte unchanged
    assert "reasoning_effort" not in out


def test_reasoning_effort_injected_for_ollama_when_set(monkeypatch):
    import packages.ai.router as router

    monkeypatch.setattr(router, "_ollama_reasoning_effort", lambda: "high")
    payload = {"model": OLLAMA_ID, "messages": []}
    out = router.with_ollama_reasoning_effort(payload, is_ollama=True)
    assert out is not payload  # a copy, not a mutation of the shared payload
    assert out["reasoning_effort"] == "high"
    assert "reasoning_effort" not in payload  # original left clean


def test_reasoning_effort_respects_caller_supplied_value(monkeypatch):
    import packages.ai.router as router

    monkeypatch.setattr(router, "_ollama_reasoning_effort", lambda: "high")
    payload = {"model": OLLAMA_ID, "messages": [], "reasoning_effort": "low"}
    out = router.with_ollama_reasoning_effort(payload, is_ollama=True)
    assert out is payload  # caller's explicit value wins — not overwritten
    assert out["reasoning_effort"] == "low"


def test_reasoning_effort_setting_validates_value(monkeypatch):
    """Only high/medium/low are honoured; anything else means 'unset'."""
    from packages.config.settings import Settings

    monkeypatch.setenv("OLLAMA_REASONING_EFFORT", "banana")
    assert Settings().ollama_reasoning_effort_value == ""
    monkeypatch.setenv("OLLAMA_REASONING_EFFORT", "HIGH")
    assert Settings().ollama_reasoning_effort_value == "high"
