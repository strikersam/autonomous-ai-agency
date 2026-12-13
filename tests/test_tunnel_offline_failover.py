"""Regression tests: a home-PC provider behind an ngrok tunnel that is switched off.

ngrok answers for an offline endpoint with ``404`` + ``Ngrok-Error-Code:
ERR_NGROK_3200``. The router used to read that as "model not found", skip the
model for 30 minutes and tell the watchdog to "check the model id" — so the
agency kept ignoring the PC for half an hour after it came back on. An offline
tunnel is a down provider: fail over now, short cooldown, model not marked dead.
"""

from __future__ import annotations

import httpx
import pytest

from packages.ai.router import (
    ProviderConfig,
    ProviderRouter,
    _is_model_dead,
    clear_cooldowns,
    is_provider_on_cooldown,
)

_OFFLINE_HEADERS = {"Ngrok-Error-Code": "ERR_NGROK_3200", "Content-Type": "text/html"}


@pytest.fixture(autouse=True)
async def reset_state():
    await clear_cooldowns()
    yield
    await clear_cooldowns()


def _providers() -> list[ProviderConfig]:
    home_pc = ProviderConfig(
        "home-pc", "openai-compatible", "https://home.ngrok-free.dev/v1",
        api_key="k", default_model="qwen3.6:35b-a3b", priority=-50,
    )
    cloud = ProviderConfig(
        "cloud", "openai-compatible", "https://cloud.example/v1",
        api_key="k", default_model="cloud-model", priority=10,
    )
    return [home_pc, cloud]


def _fake_post(tried: list[str]):
    async def fake_post_chat(self, provider, payload, timeout_sec):
        tried.append(provider.provider_id)
        if provider.provider_id == "home-pc":
            return httpx.Response(404, headers=_OFFLINE_HEADERS, text="<html>offline</html>")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
    return fake_post_chat


@pytest.mark.anyio
async def test_offline_tunnel_fails_over_to_cloud(monkeypatch):
    tried: list[str] = []
    monkeypatch.setattr(ProviderRouter, "_post_chat", _fake_post(tried))

    result = await ProviderRouter(_providers()).chat_completion(
        {"model": "qwen3.6:35b-a3b", "messages": [{"role": "user", "content": "hi"}]},
        max_retries=0,
    )

    assert result.provider.provider_id == "cloud"
    assert tried[0] == "home-pc"


@pytest.mark.anyio
async def test_offline_tunnel_does_not_mark_model_dead(monkeypatch):
    monkeypatch.setattr(ProviderRouter, "_post_chat", _fake_post([]))

    await ProviderRouter(_providers()).chat_completion(
        {"model": "qwen3.6:35b-a3b", "messages": [{"role": "user", "content": "hi"}]},
        max_retries=0,
    )

    # The model is fine; the machine is off. It must be retried soon, not in 30 min.
    assert _is_model_dead("home-pc", "qwen3.6:35b-a3b") is False
    assert await is_provider_on_cooldown("home-pc") is True


@pytest.mark.anyio
async def test_plain_404_still_marks_model_dead(monkeypatch):
    """A real provider 404 (no tunnel header) keeps the existing per-model skip."""
    async def fake_post_chat(self, provider, payload, timeout_sec):
        if provider.provider_id == "home-pc":
            return httpx.Response(404, json={"error": "model not found"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(ProviderRouter, "_post_chat", fake_post_chat)
    await ProviderRouter(_providers()).chat_completion(
        {"model": "qwen3.6:35b-a3b", "messages": [{"role": "user", "content": "hi"}]},
        max_retries=0,
    )

    assert _is_model_dead("home-pc", "qwen3.6:35b-a3b") is True
