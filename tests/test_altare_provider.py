"""tests/test_altare_provider.py — Altare AI Platform wiring.

Regression coverage for adding inference.altare.global as a paid brain
provider (2026-12-11). Checks every sync point a new provider touches:

  1. ``config/models.yaml`` + the ``BrainProvider`` Literal + the hardcoded
     fallback dicts in ``packages/ai/brain_config.py`` agree.
  2. ``services/brain_failover.py`` registry entry.
  3. ``packages/ai/router.py`` classifies it commercial (paid-gated).
  4. The failover client builds the real endpoint URL.
  5. Cost table prices the ids Altare alone serves, without re-pricing the
     bare ids other providers already own.
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys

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

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

# Chat models from GET https://inference.altare.global/v1/models (2026-12-11),
# ungated first, the two gated flagships last.
EXPECTED_MODELS = [
    "qwen3.8-27b",
    "gpt-oss-120b",
    "gemma-4-26b",
    "glm-4.7-flash",
    "gpt-oss-20b",
    "deepseek-v4.1-flash",
    "glm-5.3",
]
GATED = {"glm-5.3", "deepseek-v4.1-flash"}


def test_altare_in_literal_and_catalog():
    assert "altare" in all_provider_ids()
    assert PROVIDER_KEY_ENV["altare"] == "AGENCY_ALTARE_API_KEY"
    assert PROVIDER_DEFAULT_BASE_URL["altare"] == "https://inference.altare.global/v1"
    assert get_provider_tier("altare") == "paid"


def test_altare_candidates_and_presets():
    assert PROVIDER_CANDIDATES["altare"] == EXPECTED_MODELS
    presets = PROVIDER_PRESETS["altare"]
    for role in ("planner", "executor", "verifier", "judge"):
        assert presets[role] in EXPECTED_MODELS
        # A Starter plan can refuse gated models with 403 model_not_allowed.
        assert presets[role] not in GATED


def test_altare_is_opt_in_not_auto_selected():
    # Paid provider: never picked by key-presence auto-config.
    assert "altare" not in RECOMMENDED_PROVIDER_PRIORITY


def test_yaml_mirrors_brain_config():
    cfg = yaml.safe_load((REPO_ROOT / "config" / "models.yaml").read_text())
    entry = cfg["providers"]["altare"]
    assert entry["tier"] == "paid"
    assert entry["key_env"] == "AGENCY_ALTARE_API_KEY"
    assert entry["base_url_env"] == "ALTARE_BASE_URL"
    assert entry["default_base_url"] == PROVIDER_DEFAULT_BASE_URL["altare"]
    assert entry["candidates"] == EXPECTED_MODELS
    assert entry["role_presets"] == PROVIDER_PRESETS["altare"]
    assert "altare" not in cfg["recommended_priority"]


def test_brain_failover_registry_entry():
    import services.brain_failover as bf

    reg = {p["id"]: p for p in bf._PROVIDER_REGISTRY}
    entry = reg["altare"]
    assert entry["tier"] == "paid"
    assert entry["key_env"] == "AGENCY_ALTARE_API_KEY"
    assert entry["base_url_env"] == "ALTARE_BASE_URL"
    assert entry["default_base_url"] == "https://inference.altare.global/v1"
    assert entry["models"] == EXPECTED_MODELS
    assert entry["default_model"] == EXPECTED_MODELS[0]


def test_router_classifies_altare_commercial():
    from packages.ai.router import provider_access_tier

    by_id = {"provider_id": "altare", "type": "openai-compatible",
             "base_url": "https://inference.altare.global/v1"}
    by_host = {"provider_id": "some-altare-record", "type": "openai-compatible",
               "base_url": "https://inference.altare.global/v1"}
    assert provider_access_tier(by_id) == "commercial"
    assert provider_access_tier(by_host) == "commercial"


def test_failover_client_builds_real_endpoint():
    from packages.ai.failover_client import _build_request

    class _P:
        id = "altare"
        base_url = "https://inference.altare.global/v1"
        api_key = "alt_inf_dummy"

    url, headers, is_anthropic = _build_request(_P())
    assert is_anthropic is False
    assert url == "https://inference.altare.global/v1/chat/completions"
    assert headers["Authorization"] == "Bearer alt_inf_dummy"


def test_cost_table_prices_altare_only_ids():
    from packages.ai.cost_tracker import cost_for_tokens

    million = 1_000_000
    assert round(cost_for_tokens("qwen3.8-27b", million, million), 4) == 3.65
    assert round(cost_for_tokens("gemma-4-26b", million, million), 4) == 0.40
    assert round(cost_for_tokens("glm-4.7-flash", million, million), 4) == 0.4605
    assert round(cost_for_tokens("gpt-oss-20b", million, million), 4) == 0.50
    assert round(cost_for_tokens("deepseek-v4.1-flash", million, million), 4) == 1.50
    # Other providers' ids keep their existing prices.
    assert cost_for_tokens("deepseek-ai/deepseek-v4.1-flash", million, million) == 0.0
    assert cost_for_tokens("openai/gpt-oss-20b", million, million) == 0.0
    assert round(cost_for_tokens("qwen/qwen3.8-27b", million, million), 4) == 4.80
    assert round(cost_for_tokens("openai.gpt-oss-20b-1:0", million, million), 4) == 0.37


def test_gateway_default_model_honours_env_override(monkeypatch):
    # Regression: the YAML hardcoded qwen3.8-27b, so the documented
    # ALTARE_DEFAULT_MODEL override was silently ignored.
    from packages.llm.config import load_config

    monkeypatch.setenv("ALTARE_DEFAULT_MODEL", "gemma-4-26b")
    assert load_config().providers["altare"].default_model == "gemma-4-26b"
    monkeypatch.delenv("ALTARE_DEFAULT_MODEL")
    assert load_config().providers["altare"].default_model == "qwen3.8-27b"


def test_gateway_scopes_model_not_allowed_403_to_the_model():
    # Regression: a plan-excluded model answered 403 model_not_allowed, which the
    # gateway classified as a permanent provider error, auto-disabling Altare.
    from packages.llm.types import TransientError
    from packages.llm.providers.base import classify_error

    for body in ('{"error":{"code":"model_not_allowed"}}',
                 # Real Altare wording: "upgrade your plan" also matches the funds
                 # check, which would quarantine the whole provider for 24 h.
                 '{"error":{"code":"model_not_allowed",'
                 '"message":"Upgrade your plan to access this model"}}'):
        err = classify_error(403, body, provider_id="altare")
        assert isinstance(err, TransientError) and err.scope == "model", body
    # A plain 403 (bad key) still blames the provider.
    assert not (isinstance(classify_error(403, "forbidden", provider_id="altare"), TransientError))


def test_echoed_model_not_allowed_token_does_not_hide_a_funds_refusal():
    # Regression: the check matched the raw body, so a funds refusal that echoed
    # request text containing the token was scoped to one model, leaving a
    # credit-less provider in rotation. Only the parsed error code counts.
    from packages.llm.types import TransientError
    from packages.llm.providers.base import classify_error
    from packages.llm.quarantine import is_model_not_allowed

    body = ('{"error":{"code":"insufficient_quota","message":"Upgrade your plan"},'
            '"input":"why do I get model_not_allowed"}')
    err = classify_error(403, body, provider_id="altare")
    assert not (isinstance(err, TransientError) and err.scope == "model")
    assert not is_model_not_allowed(403, body)
    assert is_model_not_allowed(403, '{"code":"model_not_allowed"}')
    assert not is_model_not_allowed(400, '{"error":{"code":"model_not_allowed"}}')
    assert not is_model_not_allowed(403, "model_not_allowed")  # unparsed text


def _key_seen_by_a_fresh_process(suffix: str = "", **env: str) -> str:
    code = (
        "import os; from packages.ai.brain_config import PROVIDER_KEY_ENV as k; "
        f"print(os.environ.get(k['altare'] + '{suffix}', ''))"
    )
    base = {k: v for k, v in os.environ.items() if "ALTARE" not in k}
    done = subprocess.run(  # nosec B603 - our own interpreter, fixed code
        [sys.executable, "-c", code], env={**base, **env}, capture_output=True, text=True, check=True,
    )
    return done.stdout.strip().splitlines()[-1] if done.stdout.strip() else ""


def test_old_key_name_still_works_and_the_new_one_wins():
    assert _key_seen_by_a_fresh_process(ALTARE_API_KEY="old") == "old"
    assert _key_seen_by_a_fresh_process(ALTARE_API_KEY="old", AGENCY_ALTARE_API_KEY="new") == "new"
    assert _key_seen_by_a_fresh_process() == ""


def test_old_backup_keys_stay_in_rotation_unless_the_new_name_is_used():
    assert _key_seen_by_a_fresh_process("_2", ALTARE_API_KEY="a", ALTARE_API_KEY_2="b") == "b"
    assert _key_seen_by_a_fresh_process("_POOL", ALTARE_API_KEY_POOL="a,b") == "a,b"
    assert _key_seen_by_a_fresh_process("_2", AGENCY_ALTARE_API_KEY="new", ALTARE_API_KEY_2="b") == ""


def test_operator_secrets_avoid_the_prefix_altare_refuses():
    from packages.config.control_catalogue import CONTROLS
    from packages.integrations.mcp_registry import _specs

    names = {PROVIDER_KEY_ENV["altare"]}
    names |= {r for s in _specs() if s.server_id == "altare" for r in s.requires}
    names |= {r for c in CONTROLS if c.key.startswith("ALTARE") for r in c.requires}
    assert names == {"AGENCY_ALTARE_API_KEY", "AGENCY_ALTARE_TOKEN"}


def test_auth_failure_names_the_variable_to_check():
    from services.brain_liveness import _describe_http_status

    assert "check AGENCY_ALTARE_API_KEY" in _describe_http_status(401, "", "altare")
    assert "check GROQ_API_KEY" in _describe_http_status(401, "", "groq")
