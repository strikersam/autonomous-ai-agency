"""tests/test_subq_provider.py — SubQ (api.subq.ai) wiring.

Regression coverage for adding SubQ Savant as a free brain provider
(2026-12-18). Checks every sync point a new provider touches, plus the
sampling guard: Savant answers 400 for any temperature other than 1 and for
``reasoning_effort: "none"`` (docs.subq.ai, Models → Defaults and restrictions).
"""
from __future__ import annotations

import pathlib

import yaml

from packages.ai.brain_config import (
    PROVIDER_CANDIDATES,
    PROVIDER_DEFAULT_BASE_URL,
    PROVIDER_KEY_ENV,
    PROVIDER_PRESETS,
    RECOMMENDED_PROVIDER_PRIORITY,
    all_provider_ids,
    get_provider_tier,
)
from packages.ai.router import with_fixed_sampling

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE_URL = "https://api.subq.ai/v1"
MODELS = ["subq-savant-1.4"]


def test_subq_in_literal_and_catalog():
    assert "subq" in all_provider_ids()
    assert PROVIDER_KEY_ENV["subq"] == "SUBQ_API_KEY"
    assert PROVIDER_DEFAULT_BASE_URL["subq"] == BASE_URL
    assert get_provider_tier("subq") == "free"
    assert PROVIDER_CANDIDATES["subq"] == MODELS
    assert set(PROVIDER_PRESETS["subq"].values()) == set(MODELS)


def test_subq_is_opt_in_not_recommended():
    # Unprobed: never picked by key-presence auto-config.
    assert "subq" not in RECOMMENDED_PROVIDER_PRIORITY


def test_yaml_mirrors_brain_config():
    cfg = yaml.safe_load((REPO_ROOT / "config" / "models.yaml").read_text())
    entry = cfg["providers"]["subq"]
    assert entry["tier"] == "free"
    assert entry["key_env"] == "SUBQ_API_KEY"
    assert entry["base_url_env"] == "SUBQ_BASE_URL"
    assert entry["default_base_url"] == BASE_URL
    assert entry["candidates"] == MODELS
    assert entry["role_presets"] == PROVIDER_PRESETS["subq"]
    assert "subq" not in cfg["recommended_priority"]


def test_llm_catalogue_declares_savant_explicit_only():
    cfg = yaml.safe_load((REPO_ROOT / "config" / "llm" / "models.yaml").read_text())
    entry = cfg["models"]["subq-savant-1.4"]
    assert entry["provider"] == "subq"
    assert entry["priority"] == 99
    assert entry["context_window"] == 4194304


def test_brain_failover_registry_entry_is_last_free():
    import services.brain_failover as bf

    reg = bf._PROVIDER_REGISTRY
    ids = [p["id"] for p in reg]
    entry = reg[ids.index("subq")]
    assert entry["tier"] == "free"
    assert entry["key_env"] == "SUBQ_API_KEY"
    assert entry["default_base_url"] == BASE_URL
    assert entry["models"] == MODELS
    # Slow reasoning model, unprobed: behind every other free provider listed
    # before the paid block.
    assert reg[ids.index("subq") + 1]["tier"] == "paid"


def test_router_classifies_subq_free():
    from packages.ai.router import provider_access_tier

    assert provider_access_tier(
        {"provider_id": "subq", "type": "openai-compatible", "base_url": BASE_URL}
    ) == "free_cloud"
    assert provider_access_tier(
        {"provider_id": "x-subq", "type": "openai-compatible", "base_url": BASE_URL}
    ) == "free_cloud"


def test_failover_client_builds_real_endpoint():
    from packages.ai.failover_client import _build_request

    class _P:
        id = "subq"
        base_url = BASE_URL
        api_key = "dummy"

    url, headers, is_anthropic = _build_request(_P())
    assert is_anthropic is False
    assert url == "https://api.subq.ai/v1/chat/completions"
    assert headers["Authorization"] == "Bearer dummy"


def test_cost_is_zero():
    from packages.ai.cost_tracker import cost_for_tokens

    assert cost_for_tokens("subq-savant-1.4", 1_000_000, 1_000_000) == 0.0


def test_gateway_default_model_and_override(monkeypatch):
    from packages.llm.config import load_config

    monkeypatch.delenv("SUBQ_DEFAULT_MODEL", raising=False)
    assert load_config().providers["subq"].default_model == "subq-savant-1.4"
    monkeypatch.setenv("SUBQ_DEFAULT_MODEL", "subq-savant-latest")
    assert load_config().providers["subq"].default_model == "subq-savant-latest"


class TestFixedSampling:
    def test_strips_non_default_temperature_for_savant(self):
        out = with_fixed_sampling({"model": "subq-savant-1.4", "temperature": 0.2, "messages": []})
        assert "temperature" not in out
        assert out["messages"] == []

    def test_keeps_temperature_one(self):
        payload = {"model": "subq-savant-latest", "temperature": 1}
        assert with_fixed_sampling(payload) is payload

    def test_strips_reasoning_effort_none(self):
        out = with_fixed_sampling({"model": "subq-savant-1.4", "reasoning_effort": "none"})
        assert "reasoning_effort" not in out

    def test_keeps_valid_reasoning_effort(self):
        out = with_fixed_sampling(
            {"model": "subq-savant-1.4", "reasoning_effort": "low", "temperature": 0.0}
        )
        assert out["reasoning_effort"] == "low"
        assert "temperature" not in out

    def test_raises_small_output_cap_for_savant(self):
        # Regression: a 1k cap was spent on reasoning and Savant answered content=null.
        from packages.ai.router import SAVANT_MIN_OUTPUT_TOKENS

        out = with_fixed_sampling({"model": "subq-savant-1.4", "max_tokens": 1024, "temperature": 1})
        assert out["max_tokens"] == SAVANT_MIN_OUTPUT_TOKENS
        big = {"model": "subq-savant-1.4", "max_tokens": 50000}
        assert with_fixed_sampling(big) is big

    def test_other_models_untouched(self):
        payload = {"model": "qwen3.8-27b", "temperature": 0.2, "reasoning_effort": "none", "max_tokens": 16}
        assert with_fixed_sampling(payload) is payload

    def test_gateway_payload_applies_guard(self):
        from packages.llm.config import ProviderConfig
        from packages.llm.providers.base import OpenAICompatible
        from packages.llm.types import LLMRequest

        provider = OpenAICompatible(
            ProviderConfig(id="subq", kind="openai", base_url=BASE_URL)
        )
        req = LLMRequest(messages=[{"role": "user", "content": "hi"}], temperature=0.3)
        assert "temperature" not in provider.build_payload(req, "subq-savant-1.4")
        assert provider.build_payload(req, "other-model")["temperature"] == 0.3


class _Capture:
    """Stand-in for httpx.AsyncClient that records the JSON it was sent."""

    sent: list[dict] = []

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def post(self, url, json=None, headers=None):
        import httpx

        _Capture.sent.append(json)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]},
            request=httpx.Request("POST", url),
        )


async def test_liveness_probe_sends_no_temperature_to_savant(monkeypatch):
    # Regression (verifier finding): the probe sent temperature 0, SubQ answers
    # 400, and backend/server.py refuses to persist a model the probe calls dead.
    import services.brain_liveness as bl

    _Capture.sent = []
    monkeypatch.setattr(bl.httpx, "AsyncClient", _Capture)
    result = await bl._probe_openai_compat("subq", "subq-savant-1.4", BASE_URL, "k", 5.0, 0.0)
    assert result.live
    assert "temperature" not in _Capture.sent[0]
    # The probe reads only the status code: it must stay tiny, not take Savant's floor.
    assert _Capture.sent[0]["max_tokens"] == bl._PROBE_MAX_TOKENS


async def test_db_provider_chat_sends_no_temperature_to_savant():
    from backend.llm_providers import LlmProviderConfig, chat_completion_text

    _Capture.sent = []
    provider = LlmProviderConfig(
        type="openai-compatible", base_url=BASE_URL, api_key="k",
        default_model="subq-savant-1.4",
    )
    await chat_completion_text(
        provider, messages=[{"role": "user", "content": "hi"}], model=None,
        temperature=0.2, client=_Capture(),
    )
    assert "temperature" not in _Capture.sent[0]
