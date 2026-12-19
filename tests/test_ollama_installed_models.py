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


# ── The operator's home PC behind a tunnel (2026-12-18) ──────────────────────
# The home PC is registered as an *openai-compatible* record (its tunnel URL
# ends in /v1), not as type "ollama", so the check above never ran for it. Every
# agent step then sent the preset ``deepseek-r1:32b`` and its ``-16k`` sibling
# first, each one a 404 round trip through the tunnel, before reaching the
# record's own default model.

_PC_TAGS = {"models": [{"name": "qwen4:35b-a3b-q4_K_M", "size": 36_000_000_000}]}


def _home_pc() -> ProviderConfig:
    return ProviderConfig(
        "home-pc", "openai-compatible", "https://pc.ngrok-free.dev/v1",
        default_model="qwen4:35b-a3b-q4_K_M", priority=0,
    )


def _operator_brain(monkeypatch, provider_id: str | None) -> None:
    from services import operator_brain_provider

    details = None if provider_id is None else {
        "provider_id": provider_id, "name": "PC", "base_url": "https://pc.ngrok-free.dev/v1",
        "api_key": "", "default_model": "qwen4:35b-a3b-q4_K_M",
    }
    monkeypatch.setattr(operator_brain_provider, "operator_local_brain", lambda: details)


@pytest.mark.anyio
async def test_operator_home_pc_skips_models_it_has_not_installed(monkeypatch):
    _operator_brain(monkeypatch, "home-pc")
    _patch_tags(monkeypatch, lambda req: httpx.Response(200, json=_PC_TAGS))
    tried = _record_post_chat(monkeypatch)

    result = await ProviderRouter([_home_pc()]).chat_completion(
        {"model": "deepseek-r1:32b", "messages": [{"role": "user", "content": "hi"}]},
        model_fallbacks=["deepseek-r1:32b-16k"],
        max_retries=0,
    )

    assert tried == ["qwen4:35b-a3b-q4_K_M"]
    assert result.model == "qwen4:35b-a3b-q4_K_M"


@pytest.mark.anyio
async def test_openai_compatible_record_that_is_not_the_operator_brain_is_untouched(monkeypatch):
    _operator_brain(monkeypatch, "someone-else")
    lookups: list[str] = []

    def tags(req):
        lookups.append(str(req.url))
        return httpx.Response(200, json=_PC_TAGS)

    _patch_tags(monkeypatch, tags)
    tried = _record_post_chat(monkeypatch)

    await ProviderRouter([_home_pc()]).chat_completion(
        {"model": "deepseek-r1:32b", "messages": [{"role": "user", "content": "hi"}]},
        max_retries=0,
    )

    assert lookups == []
    assert tried == ["deepseek-r1:32b"]


def test_lists_installed_models_survives_a_broken_operator_lookup(monkeypatch):
    from services import operator_brain_provider

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(operator_brain_provider, "operator_local_brain", boom)
    assert ollama_models.lists_installed_models("openai-compatible", "home-pc") is False
    assert ollama_models.lists_installed_models("ollama", "anything") is True


@pytest.mark.anyio
async def test_home_pc_keeps_an_explicit_proxy_alias(monkeypatch):
    """A MODEL_MAP alias such as ``coding`` is never in /api/tags; the PC's proxy resolves it."""
    _operator_brain(monkeypatch, "home-pc")
    _patch_tags(monkeypatch, lambda req: httpx.Response(200, json=_PC_TAGS))
    tried = _record_post_chat(monkeypatch)

    result = await ProviderRouter([_home_pc()]).chat_completion(
        {"model": "coding", "messages": [{"role": "user", "content": "hi"}]},
        max_retries=0,
    )

    assert tried == ["coding"]
    assert result.model == "coding"


@pytest.mark.anyio
async def test_plain_ollama_still_drops_an_uninstalled_bare_name(monkeypatch):
    """Real Ollama has no alias map: an uninstalled bare name would only 404."""
    _patch_tags(monkeypatch, lambda req: httpx.Response(200, json=_TAGS))
    tried = _record_post_chat(monkeypatch)

    await ProviderRouter([_ollama(default_model="qwen2.5-coder:7b")]).chat_completion(
        {"model": "coding", "messages": [{"role": "user", "content": "hi"}]},
        max_retries=0,
    )

    assert tried == ["qwen2.5-coder:7b"]


def test_keep_preserves_only_the_named_model():
    installed = [("qwen4:35b-a3b-q4_K_M", 1)]
    assert ollama_models.pick_installed(
        ["coding", "north-mini-code-1.0", "qwen4:35b-a3b-q4_K_M"], installed, keep={"coding"},
    ) == ["coding", "qwen4:35b-a3b-q4_K_M"]


@pytest.mark.anyio
async def test_substituted_installed_model_still_honours_the_deny_list(monkeypatch):
    """The largest installed model must not be sent when the operator has denied it."""
    from packages.config import settings

    monkeypatch.setattr(settings, "denied_model_ids_raw", "qwen4:35b-a3b-q4_K_M")
    _operator_brain(monkeypatch, "home-pc")
    _patch_tags(monkeypatch, lambda req: httpx.Response(200, json=_PC_TAGS))
    tried = _record_post_chat(monkeypatch)
    home_pc = ProviderConfig(
        "home-pc", "openai-compatible", "https://pc.ngrok-free.dev/v1",
        default_model="deepseek-r1:32b", priority=0,
    )

    with pytest.raises(Exception):
        await ProviderRouter([home_pc]).chat_completion(
            {"model": "deepseek-r1:32b", "messages": [{"role": "user", "content": "hi"}]},
            max_retries=0,
        )

    assert tried == []


@pytest.mark.anyio
async def test_home_pc_keeps_a_default_proxy_alias(monkeypatch):
    """A record whose default is a MODEL_MAP alias keeps it when the request names none."""
    _operator_brain(monkeypatch, "home-pc")
    _patch_tags(monkeypatch, lambda req: httpx.Response(200, json=_PC_TAGS))
    tried = _record_post_chat(monkeypatch)
    home_pc = ProviderConfig(
        "home-pc", "openai-compatible", "https://pc.ngrok-free.dev/v1",
        default_model="coding", priority=0,
    )

    await ProviderRouter([home_pc]).chat_completion(
        {"messages": [{"role": "user", "content": "hi"}]}, max_retries=0,
    )

    assert tried == ["coding"]


@pytest.mark.anyio
async def test_home_pc_keeps_a_fallback_proxy_alias(monkeypatch):
    """An alias in model_fallbacks survives when the requested tagged model is not installed."""
    _operator_brain(monkeypatch, "home-pc")
    _patch_tags(monkeypatch, lambda req: httpx.Response(200, json=_PC_TAGS))
    tried = _record_post_chat(monkeypatch)

    await ProviderRouter([_home_pc()]).chat_completion(
        {"model": "deepseek-r1:32b", "messages": [{"role": "user", "content": "hi"}]},
        model_fallbacks=["coding"], max_retries=0,
    )

    assert tried[0] == "coding"
    assert "deepseek-r1:32b" not in tried
