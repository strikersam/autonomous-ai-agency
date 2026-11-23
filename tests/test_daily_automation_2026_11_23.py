"""tests/test_daily_automation_2026_11_23.py — Daily automation 2026-11-23.

Changes shipped today:
- **GPT-6.2 Astra declared in model catalogue** (``gpt-6.2-astra``).
  OpenAI's successor to GPT-6 Astra, released 2026-11-17. Same frontier
  reasoning capability at a 20 % lower price ($8/$40 per MTok, down from
  $10/$50). Cached input: $0.40/MTok (5 % of input rate). Long-context tier
  (>272K tokens): $16.00/$60.00 per MTok. Context: 1,050,000 tokens; max
  output: 128K. OpenRouter ID: ``openai/gpt-6.2-astra``.
  Sources: ghacks.net/2026/11/18/openai-releases-gpt-6-2-astra-and-sol,
           aiweekly.co/alerts/openai-ships-gpt-62-astra-at-840-per-million-tokens,
           requesty.ai/blog/gpt-6-2-sol-astra-pricing-benchmarks, 2026-11-17.

- **GPT-6.2 Sol declared in model catalogue** (``gpt-6.2-sol``).
  OpenAI's successor to GPT-6.1 Sol, released 2026-11-17. Improved
  performance at the same price point ($2/$10 per MTok). Cached input:
  $0.10/MTok (5 % of input rate). Context: 1,050,000 tokens; max output: 128K.
  OpenRouter ID: ``openai/gpt-6.2-sol``.
  Sources: same as above.

Files changed:
  ``config/llm/models.yaml``,
  ``packages/ai/cost_tracker.py``,
  ``CHANGELOG.md``, ``docs/changelog.md``,
  ``README.md``,
  ``tests/test_daily_automation_2026_11_23.py`` (this file).
"""
from __future__ import annotations

import importlib.util
import pathlib

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ASTRA62_ID = "gpt-6.2-astra"
ASTRA62_OR_ID = "openai/gpt-6.2-astra"
ASTRA62_INPUT_COST = 8.0
ASTRA62_OUTPUT_COST = 40.0
ASTRA62_CACHE_FRACTION = 0.05
ASTRA62_LONG_CTX_THRESHOLD = 272_000
ASTRA62_LONG_CTX_INPUT = 16.0
ASTRA62_LONG_CTX_OUTPUT = 60.0

SOL62_ID = "gpt-6.2-sol"
SOL62_OR_ID = "openai/gpt-6.2-sol"
SOL62_INPUT_COST = 2.0
SOL62_OUTPUT_COST = 10.0
SOL62_CACHE_FRACTION = 0.05


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def ct():
    spec = importlib.util.spec_from_file_location(
        "cost_tracker_2026_11_23",
        REPO_ROOT / "packages" / "ai" / "cost_tracker.py",
    )
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


@pytest.fixture(scope="module")
def llm_models():
    return yaml.safe_load(
        (REPO_ROOT / "config" / "llm" / "models.yaml").read_text()
    )


# ---------------------------------------------------------------------------
# GPT-6.2 Astra — model catalogue
# ---------------------------------------------------------------------------


class TestAstra62Catalogue:
    def test_present_in_llm_models(self, llm_models):
        models = llm_models.get("models", {})
        assert ASTRA62_ID in models, f"{ASTRA62_ID} not found in config/llm/models.yaml"

    def test_provider_is_openrouter(self, llm_models):
        entry = llm_models["models"][ASTRA62_ID]
        assert entry["provider"] == "openrouter"

    def test_context_window(self, llm_models):
        entry = llm_models["models"][ASTRA62_ID]
        assert entry["context_window"] >= 1_000_000

    def test_max_output_tokens(self, llm_models):
        entry = llm_models["models"][ASTRA62_ID]
        assert entry["max_output_tokens"] >= 128_000

    def test_supports_tools(self, llm_models):
        entry = llm_models["models"][ASTRA62_ID]
        assert entry.get("supports_tools") is True

    def test_supports_images(self, llm_models):
        entry = llm_models["models"][ASTRA62_ID]
        assert entry.get("supports_images") is True

    def test_input_cost(self, llm_models):
        entry = llm_models["models"][ASTRA62_ID]
        assert abs(entry["input_cost_per_1m"] - ASTRA62_INPUT_COST) < 0.01

    def test_output_cost(self, llm_models):
        entry = llm_models["models"][ASTRA62_ID]
        assert abs(entry["output_cost_per_1m"] - ASTRA62_OUTPUT_COST) < 0.01

    def test_priority_explicit_only(self, llm_models):
        entry = llm_models["models"][ASTRA62_ID]
        assert entry.get("priority", 0) >= 99

    def test_cheaper_than_astra_60(self, llm_models):
        """GPT-6.2 Astra must cost less per input MTok than GPT-6 Astra."""
        astra62 = llm_models["models"][ASTRA62_ID]
        # gpt-6-astra is cost-tracker-only (no YAML entry); its cost was $10/MTok.
        assert astra62["input_cost_per_1m"] < 10.0, (
            "GPT-6.2 Astra input cost must be below $10/MTok (GPT-6 Astra's rate)"
        )


# ---------------------------------------------------------------------------
# GPT-6.2 Astra — cost tracker
# ---------------------------------------------------------------------------


class TestAstra62CostTracker:
    def test_present_in_cost_table(self, ct):
        # Use 100K tokens (< 272K threshold) to stay in the standard pricing tier.
        cost = ct.cost_for_tokens(ASTRA62_ID, 100_000, 0)
        expected = ASTRA62_INPUT_COST * 0.1  # $8/MTok × 0.1M = $0.80
        assert abs(cost - expected) < 0.01

    def test_openrouter_id_in_cost_table(self, ct):
        cost = ct.cost_for_tokens(ASTRA62_OR_ID, 100_000, 0)
        expected = ASTRA62_INPUT_COST * 0.1
        assert abs(cost - expected) < 0.01

    def test_output_cost_per_token(self, ct):
        cost = ct.cost_for_tokens(ASTRA62_ID, 0, 1_000_000)
        assert abs(cost - ASTRA62_OUTPUT_COST) < 0.01

    def test_cache_read_fraction(self, ct):
        frac = ct._cache_read_fraction(ASTRA62_ID)
        assert abs(frac - ASTRA62_CACHE_FRACTION) < 0.001

    def test_openrouter_cache_read_fraction(self, ct):
        frac = ct._cache_read_fraction(ASTRA62_OR_ID)
        assert abs(frac - ASTRA62_CACHE_FRACTION) < 0.001

    def test_long_context_tier_registered(self, ct):
        tiers = ct._LONG_CONTEXT_TIERS
        assert ASTRA62_ID in tiers, "GPT-6.2 Astra must have a long-context tier entry"

    def test_long_context_threshold(self, ct):
        threshold, _, _ = ct._LONG_CONTEXT_TIERS[ASTRA62_ID]
        assert threshold == ASTRA62_LONG_CTX_THRESHOLD

    def test_long_context_input_rate(self, ct):
        _, lc_input, _ = ct._LONG_CONTEXT_TIERS[ASTRA62_ID]
        assert abs(lc_input - ASTRA62_LONG_CTX_INPUT) < 0.01

    def test_long_context_output_rate(self, ct):
        _, _, lc_output = ct._LONG_CONTEXT_TIERS[ASTRA62_ID]
        assert abs(lc_output - ASTRA62_LONG_CTX_OUTPUT) < 0.01

    def test_long_context_or_id_registered(self, ct):
        assert ASTRA62_OR_ID in ct._LONG_CONTEXT_TIERS


# ---------------------------------------------------------------------------
# GPT-6.2 Sol — model catalogue
# ---------------------------------------------------------------------------


class TestSol62Catalogue:
    def test_present_in_llm_models(self, llm_models):
        models = llm_models.get("models", {})
        assert SOL62_ID in models, f"{SOL62_ID} not found in config/llm/models.yaml"

    def test_provider_is_openrouter(self, llm_models):
        entry = llm_models["models"][SOL62_ID]
        assert entry["provider"] == "openrouter"

    def test_context_window(self, llm_models):
        entry = llm_models["models"][SOL62_ID]
        assert entry["context_window"] >= 1_000_000

    def test_supports_tools(self, llm_models):
        entry = llm_models["models"][SOL62_ID]
        assert entry.get("supports_tools") is True

    def test_input_cost(self, llm_models):
        entry = llm_models["models"][SOL62_ID]
        assert abs(entry["input_cost_per_1m"] - SOL62_INPUT_COST) < 0.01

    def test_output_cost(self, llm_models):
        entry = llm_models["models"][SOL62_ID]
        assert abs(entry["output_cost_per_1m"] - SOL62_OUTPUT_COST) < 0.01

    def test_priority_explicit_only(self, llm_models):
        entry = llm_models["models"][SOL62_ID]
        assert entry.get("priority", 0) >= 99


# ---------------------------------------------------------------------------
# GPT-6.2 Sol — cost tracker
# ---------------------------------------------------------------------------


class TestSol62CostTracker:
    def test_present_in_cost_table(self, ct):
        cost = ct.cost_for_tokens(SOL62_ID, 1_000_000, 0)
        assert abs(cost - SOL62_INPUT_COST) < 0.01

    def test_openrouter_id_in_cost_table(self, ct):
        cost = ct.cost_for_tokens(SOL62_OR_ID, 1_000_000, 0)
        assert abs(cost - SOL62_INPUT_COST) < 0.01

    def test_output_cost_per_token(self, ct):
        cost = ct.cost_for_tokens(SOL62_ID, 0, 1_000_000)
        assert abs(cost - SOL62_OUTPUT_COST) < 0.01

    def test_cache_read_fraction(self, ct):
        frac = ct._cache_read_fraction(SOL62_ID)
        assert abs(frac - SOL62_CACHE_FRACTION) < 0.001

    def test_openrouter_cache_read_fraction(self, ct):
        frac = ct._cache_read_fraction(SOL62_OR_ID)
        assert abs(frac - SOL62_CACHE_FRACTION) < 0.001

    def test_no_long_context_tier(self, ct):
        """GPT-6.2 Sol has no announced long-context pricing tier."""
        assert SOL62_ID not in ct._LONG_CONTEXT_TIERS

    def test_same_price_as_sol_61(self, ct):
        """GPT-6.2 Sol must cost the same as GPT-6.1 Sol per input MTok."""
        cost_62 = ct.cost_for_tokens(SOL62_ID, 1_000_000, 0)
        cost_61 = ct.cost_for_tokens("gpt-6.1-sol", 1_000_000, 0)
        assert abs(cost_62 - cost_61) < 0.01, (
            "GPT-6.2 Sol must have the same input price as GPT-6.1 Sol"
        )


# ---------------------------------------------------------------------------
# Catalogue count — no unexpected entries removed
# ---------------------------------------------------------------------------


class TestCatalogueCount:
    def test_catalogue_has_expected_minimum(self, llm_models):
        models = llm_models.get("models", {})
        # Must have at least the two new entries (93 existed on 2026-11-22 → 95 today)
        assert len(models) >= 95, (
            f"Expected at least 95 models in catalogue, found {len(models)}"
        )
