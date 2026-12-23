"""Z.ai and OpenRouter serve on their free models, and only on those.

Both keys were configured but unused: the catalogue named paid models only, so
``local_first_free_cloud`` refused every one of them. The free ids below each
returned HTTP 200 with a real completion on 2026-12-23.
"""
from __future__ import annotations

import pytest

from packages.ai import inference_policy as ip
from packages.ai import model_discovery
from packages.ai.failover_client import _models_to_try
from services import brain_failover as bf

ZAI_URL = "https://api.z.ai/api/paas/v4"
OPENROUTER_URL = "https://openrouter.ai/api/v1"
ZAI_FREE = "glm-4.5-flash"
OPENROUTER_FREE = "nvidia/nemotron-3-ultra-550b-a55b:free"
# HTTP 404 "This model is unavailable for free" on 2026-12-23.
NO_LONGER_FREE = ("nvidia/nemotron-3-super-120b-a12b:free", "qwen/qwen3.8-27b:free")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.delenv("ZAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENROUTER_BASE_URL", raising=False)
    monkeypatch.setenv("PROVIDER_PRIVACY_MODE", "local_first_free_cloud")
    model_discovery.reset_cache()
    yield
    model_discovery.reset_cache()


def _provider(monkeypatch, pid: str, *, paid: bool):
    monkeypatch.setattr(bf, "paid_providers_allowed", lambda: paid)
    return bf.BrainFailoverManager().get_provider(pid)


def test_only_the_free_zai_model_counts_as_free():
    assert ip.permits("zai", ZAI_URL, ZAI_FREE)
    for paid in ("glm-5.2", "glm-5.1", "glm-4.7", None):
        assert not ip.permits("zai", ZAI_URL, paid)


@pytest.mark.parametrize("paid", [True, False])
def test_both_providers_are_usable_in_free_mode(monkeypatch, paid):
    for pid, model in (("zai", ZAI_FREE), ("openrouter", OPENROUTER_FREE)):
        provider = _provider(monkeypatch, pid, paid=paid)
        assert provider is not None, pid
        assert provider.default_model == model
        assert bf._policy_refusal(provider) is None


def test_zai_free_model_survives_a_listing_that_omits_it(monkeypatch):
    """Z.ai's /models lists only its paid models, yet serves the free one."""
    provider = _provider(monkeypatch, "zai", paid=False)
    monkeypatch.setattr(model_discovery, "cached_models", lambda _pid: ["glm-5.2", "glm-5.4"])
    assert _models_to_try(provider, ZAI_FREE)[0] == ZAI_FREE


def test_openrouter_never_offers_a_paid_model_while_paid_is_off(monkeypatch):
    """Even in explicit_paid mode, and even for a paid model the listing advertises."""
    monkeypatch.setenv("PROVIDER_PRIVACY_MODE", "explicit_paid")
    provider = _provider(monkeypatch, "openrouter", paid=False)
    assert provider.tier == "free"
    monkeypatch.setattr(model_discovery, "cached_models",
                        lambda _pid: ["vendor/paid", OPENROUTER_FREE, "vendor/other:free"])
    tried = _models_to_try(provider, "anthropic/claude-opus-4-8")
    assert tried == [OPENROUTER_FREE, "vendor/other:free"]


def test_openrouter_keeps_its_paid_models_when_paid_is_on(monkeypatch):
    provider = _provider(monkeypatch, "openrouter", paid=True)
    assert provider.tier == "paid"
    assert "meta-llama/llama-3.3-70b-instruct" in _models_to_try(provider, provider.default_model)


def test_paid_only_providers_still_stay_out_while_paid_is_off(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("AGENCY_ALTARE_API_KEY", "test-key")
    assert _provider(monkeypatch, "anthropic", paid=False) is None
    assert _provider(monkeypatch, "altare", paid=False) is None


def test_ids_that_stopped_being_free_are_gone_from_the_gateway():
    from packages.llm.config import load_config
    from packages.llm.registry import ModelRegistry
    from tests.test_openrouter_north_mini_free import REPO_LLM_CONFIG

    reg = ModelRegistry(load_config(REPO_LLM_CONFIG))
    assert [m for m in NO_LONGER_FREE if reg.get(m)] == []
    tools = reg.candidates(provider_id="openrouter", allow_paid=False, require_tools=True)
    assert tools[0].id == OPENROUTER_FREE


def test_glm_flash_thinking_is_off_unless_the_caller_asked():
    """Thinking used a 600-token budget before the answer was finished (live, 2026-12-23)."""
    from packages.ai.router import with_glm_flash_thinking_off

    assert with_glm_flash_thinking_off({"model": ZAI_FREE})["thinking"] == {"type": "disabled"}
    for untouched in ({"model": "glm-5.2"}, {"model": ZAI_FREE, "thinking": {"type": "enabled"}}):
        assert with_glm_flash_thinking_off(untouched) is untouched


def _saved_zai(default_model: str = "glm-5.2"):
    """The provider record an operator saved on the dashboard under the name "z.ai"."""
    from packages.ai.router import ProviderConfig

    return ProviderConfig(provider_id="z.ai", type="openai-compatible", api_key="k",
                          base_url="https://api.z.ai/api/paas/v4", default_model=default_model)


async def _send(monkeypatch, provider, payload):
    """Route *payload* through the main router; return the bodies it posted."""
    import json

    import httpx

    from packages.ai import router as r

    sent: list[dict] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append({"url": str(request.url), **json.loads(request.content)})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    class Client(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(transport=httpx.MockTransport(answer))

    monkeypatch.setattr(r.httpx, "AsyncClient", Client)
    try:
        await r.ProviderRouter([provider]).chat_completion(payload)
    except r.InferencePolicyBlockedError:
        pass
    return sent


@pytest.mark.asyncio
async def test_a_saved_zai_record_serves_only_a_free_model(monkeypatch):
    """Live 2026-12-23: the saved "z.ai" record was blocked as unknown_billing."""
    body = {"model": "glm-5.2", "messages": [{"role": "user", "content": "saved zai"}]}
    sent = await _send(monkeypatch, _saved_zai(), body)
    assert [s["model"] for s in sent] == [ZAI_FREE]
    assert sent[0]["url"] == "https://api.z.ai/api/paas/v4/chat/completions"
    assert sent[0]["thinking"] == {"type": "disabled"}


@pytest.mark.asyncio
async def test_a_saved_zai_record_stays_blocked_in_local_only(monkeypatch):
    monkeypatch.setenv("PROVIDER_PRIVACY_MODE", "local_only")
    body = {"model": "glm-5.2", "messages": [{"role": "user", "content": "local only"}]}
    assert await _send(monkeypatch, _saved_zai(), body) == []


def test_explicit_paid_keeps_the_saved_records_own_model(monkeypatch):
    from packages.ai.router import ProviderRouter

    monkeypatch.setenv("PROVIDER_PRIVACY_MODE", "explicit_paid")
    record = _saved_zai()
    assert ProviderRouter([record])._candidate_models(record, "", [], False) == ["glm-5.2"]


def test_a_saved_zai_record_ranks_as_a_free_cloud_not_a_home_server():
    from packages.ai.router import provider_access_tier

    assert provider_access_tier(_saved_zai()) == "free_cloud"
