"""Regression: Ollama requests must use a model that is actually installed.

The Ollama presets name models (``deepseek-r1:32b``, ``qwen3-coder:30b``,
``north-mini-code-1.0``) that a given machine may never have pulled. Before
the fix the router sent exactly those names and every call 404'd, so the local
brain looked dead while Ollama was serving other models.
"""
from __future__ import annotations

import httpx
import pytest

from packages.ai import ollama_models
from packages.ai.router import ProviderConfig, ProviderRouter, clear_cooldowns

_TAGS = {
    "models": [
        {"name": "qwen2.5-coder:7b", "size": 4_700_000_000},
        {"name": "qwen3.6:35b-a3b", "size": 23_000_000_000},
        {"name": "nomic-embed-text:latest", "size": 90_000_000_000},
    ]
}


@pytest.fixture(autouse=True)
async def _reset(monkeypatch):
    monkeypatch.setattr(ollama_models, "lookup_enabled", True)
    ollama_models.clear_cache()
    await clear_cooldowns()
    yield
    ollama_models.clear_cache()
    await clear_cooldowns()


def _ollama(default_model: str = "qwen3-coder:30b") -> ProviderConfig:
    return ProviderConfig(
        "ollama-local", "ollama", "http://localhost:11434",
        default_model=default_model, priority=0,
    )


def _patch_tags(monkeypatch, handler) -> None:
    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(ollama_models.httpx, "AsyncClient", client_factory)


def _record_post_chat(monkeypatch) -> list[str]:
    tried: list[str] = []

    async def fake_post_chat(self, provider, payload, timeout_sec):
        tried.append(payload["model"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(ProviderRouter, "_post_chat", fake_post_chat)
    return tried


@pytest.mark.anyio
async def test_uninstalled_preset_is_replaced_by_largest_installed_chat_model(monkeypatch):
    _patch_tags(monkeypatch, lambda req: httpx.Response(200, json=_TAGS))
    tried = _record_post_chat(monkeypatch)

    result = await ProviderRouter([_ollama()]).chat_completion(
        {"model": "deepseek-r1:32b", "messages": [{"role": "user", "content": "hi"}]},
        max_retries=0,
    )

    # The embedding model is bigger but cannot chat, so the 35B chat model wins.
    assert tried == ["qwen3.6:35b-a3b"]
    assert result.model == "qwen3.6:35b-a3b"


@pytest.mark.anyio
async def test_installed_requested_model_is_kept(monkeypatch):
    _patch_tags(monkeypatch, lambda req: httpx.Response(200, json=_TAGS))
    tried = _record_post_chat(monkeypatch)

    await ProviderRouter([_ollama()]).chat_completion(
        {"model": "qwen2.5-coder:7b", "messages": [{"role": "user", "content": "hi"}]},
        max_retries=0,
    )

    assert tried == ["qwen2.5-coder:7b"]


@pytest.mark.anyio
async def test_unreachable_tags_keeps_original_candidates(monkeypatch):
    def boom(req):
        raise httpx.ConnectError("refused", request=req)

    _patch_tags(monkeypatch, boom)
    tried = _record_post_chat(monkeypatch)

    await ProviderRouter([_ollama()]).chat_completion(
        {"model": "deepseek-r1:32b", "messages": [{"role": "user", "content": "hi"}]},
        max_retries=0,
    )

    assert tried == ["deepseek-r1:32b"]


def test_bare_name_matches_latest_tag():
    installed = [("llama3.2:latest", 2_000_000_000)]
    assert ollama_models.pick_installed(["llama3.2"], installed) == ["llama3.2"]
