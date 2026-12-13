"""Regression: a deliberate local Ollama brain must survive startup.

The startup safe-default migration (``backend/server.py``) reset any brain
config whose provider was not nvidia/cerebras/groq/colibri. On an operator's
own machine that rewrote an Ollama brain to NVIDIA on every boot, and with no
NVIDIA key every agent role then asked Ollama for an NVIDIA model id → 404.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from packages.ai.brain import local_brain_choice_is_deliberate
from services.brain_failover import BrainFailoverManager


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("BRAIN_PREFERENCE", "OLLAMA_BASE", "OLLAMA_BASE_URL", "OLLAMA_MODEL"):
        monkeypatch.delenv(var, raising=False)


@pytest.mark.parametrize("pref", ["ollama", "local-brain", "colibri"])
def test_local_brain_preference_is_deliberate(monkeypatch, pref):
    monkeypatch.setenv("BRAIN_PREFERENCE", pref)
    assert local_brain_choice_is_deliberate("ollama") is True
    # The preference protects the config whatever provider it currently names.
    assert local_brain_choice_is_deliberate("nvidia") is True


def test_ollama_with_explicit_base_url_is_deliberate(monkeypatch):
    assert local_brain_choice_is_deliberate("ollama", "https://my-tunnel.example") is True
    monkeypatch.setenv("OLLAMA_BASE", "http://localhost:11434")
    assert local_brain_choice_is_deliberate("ollama") is True


def test_render_default_still_migrates_unconfigured_ollama():
    """No preference and no Ollama URL (Render free tier): keep the PR #1046 reset."""
    assert local_brain_choice_is_deliberate("ollama") is False
    assert local_brain_choice_is_deliberate("google-gemini") is False


def test_startup_migration_consults_the_guard_before_resetting():
    src = Path(__file__).resolve().parents[1].joinpath("backend", "server.py").read_text(
        encoding="utf-8"
    )
    body = src[src.index("async def _migrate_brain_to_safe_default"):]
    assert "local_brain_choice_is_deliberate" in body[: body.index("needs_reset =")]


def test_failover_ollama_default_model_honours_ollama_model(monkeypatch):
    monkeypatch.setenv("OLLAMA_MODEL", "qwen3.6:35b-a3b")
    mgr = BrainFailoverManager()
    mgr._build_registry()
    ollama = mgr._providers["ollama"]
    assert ollama.default_model == "qwen3.6:35b-a3b"
    assert "qwen3.6:35b-a3b" in ollama.models
