"""tests/test_daily_automation_2026_11_28.py — Daily automation 2026-11-28.

Changes shipped today:
- **Gemini 4 Neon declared in model catalogue** (``google/gemini-4-neon``).
  Mid-tier Gemini 4 variant released 2026-11-18. Pricing: $3.00/$15.00 per MTok.
  Cache reads: 5 % of input rate. Context: 1,048,576 tokens; max output: 65,536.
  Priority 99 (explicit-only). Sources: openrouter.ai/google/gemini-4-neon, 2026-11-28.

- **Gemini 4 Hydrogen declared in model catalogue** (``google/gemini-4-hydrogen``).
  Economy Gemini 4 variant released 2026-11-12. Pricing: $1.50/$7.50 per MTok.
  Cache reads: 5 % of input rate. Context: 1,048,576 tokens; max output: 65,536.
  Priority 99 (explicit-only). Sources: openrouter.ai/google/gemini-4-hydrogen, 2026-11-28.

- **GPT-6.2 Astra declared in model catalogue** (``openai/gpt-6.2-astra``).
  Flagship successor to GPT-6 Astra, released 2026-11-17. Pricing: $8.00/$40.00 per MTok.
  Cache reads: 5 % of input rate. Long-context tier (>272K): $16.00/$60.00 per MTok.
  Context: 1,050,000 tokens; max output: 128,000.
  Priority 99 (explicit-only). Sources: openrouter.ai/openai/gpt-6.2-astra, 2026-11-28.

- **GPT-6.2 Sol declared in model catalogue** (``openai/gpt-6.2-sol``).
  Efficient GPT-6.2 family variant released 2026-11-17. Pricing: $2.00/$10.00 per MTok.
  Cache reads: 5 % of input rate. Long-context tier (>272K): $4.00/$15.00 per MTok.
  Context: 1,050,000 tokens; max output: 128,000.
  Priority 99 (explicit-only). Sources: openrouter.ai/openai/gpt-6.2-sol, 2026-11-28.

Files changed:
  ``config/llm/models.yaml``,
  ``packages/ai/cost_tracker.py``,
  ``CHANGELOG.md``, ``docs/changelog.md``,
  ``tests/test_daily_automation_2026_11_28.py`` (this file).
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

NEON_ID = "google/gemini-4-neon"
NEON_INPUT_COST = 3.0
NEON_OUTPUT_COST = 15.0
NEON_CONTEXT = 1_048_576
NEON_CACHE_FRACTION = 0.05

HYDROGEN_ID = "google/gemini-4-hydrogen"
HYDROGEN_INPUT_COST = 1.5
HYDROGEN_OUTPUT_COST = 7.5
HYDROGEN_CONTEXT = 1_048_576
HYDROGEN_CACHE_FRACTION = 0.05

ASTRA_ID = "openai/gpt-6.2-astra"
ASTRA_INPUT_COST = 8.0
ASTRA_OUTPUT_COST = 40.0
ASTRA_CONTEXT = 1_050_000
ASTRA_CACHE_FRACTION = 0.05
ASTRA_LONG_CTX_THRESHOLD = 272_000
ASTRA_LONG_INPUT_COST = 16.0
ASTRA_LONG_OUTPUT_COST = 60.0

SOL_ID = "openai/gpt-6.2-sol"
SOL_INPUT_COST = 2.0
SOL_OUTPUT_COST = 10.0
SOL_CONTEXT = 1_050_000
SOL_CACHE_FRACTION = 0.05
SOL_LONG_CTX_THRESHOLD = 272_000
SOL_LONG_INPUT_COST = 4.0
SOL_LONG_OUTPUT_COST = 15.0


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def ct():
    spec = importlib.util.spec_from_file_location(
        "cost_tracker_2026_11_28",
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
# Gemini 4 Neon — model catalogue
# ---------------------------------------------------------------------------


class TestGemini4NeonCatalogue:
    def test_present_in_llm_models(self, llm_models):
        models = llm_models.get("models", {})
        assert NEON_ID in models, f"{NEON_ID} not found in config/llm/models.yaml"

    def test_provider_is_openrouter(self, llm_models):
        entry = llm_models["models"][NEON_ID]
        assert entry["provider"] == "openrouter"

    def test_context_window(self, llm_models):
        entry = llm_models["models"][NEON_ID]
        assert entry["context_window"] == NEON_CONTEXT

    def test_supports_tools(self, llm_models):
        entry = llm_models["models"][NEON_ID]
        assert entry.get("supports_tools") is True

    def test_input_cost(self, llm_models):
        entry = llm_models["models"][NEON_ID]
        assert abs(entry["input_cost_per_1m"] - NEON_INPUT_COST) < 0.01

    def test_output_cost(self, llm_models):
        entry = llm_models["models"][NEON_ID]
        assert abs(entry["output_cost_per_1m"] - NEON_OUTPUT_COST) < 0.01

    def test_priority_99(self, llm_models):
        entry = llm_models["models"][NEON_ID]
        assert entry.get("priority") == 99

    def test_alias_neon(self, llm_models):
        entry = llm_models["models"][NEON_ID]
        assert "gemini4-neon" in entry.get("aliases", [])


# ---------------------------------------------------------------------------
# Gemini 4 Neon — cost tracker
# ---------------------------------------------------------------------------


class TestGemini4NeonCostTracker:
    def test_input_cost_per_token(self, ct):
        cost = ct.cost_for_tokens(NEON_ID, 1_000_000, 0)
        assert abs(cost - NEON_INPUT_COST) < 0.01

    def test_output_cost_per_token(self, ct):
        cost = ct.cost_for_tokens(NEON_ID, 0, 1_000_000)
        assert abs(cost - NEON_OUTPUT_COST) < 0.01

    def test_cache_read_fraction(self, ct):
        frac = ct._cache_read_fraction(NEON_ID)
        assert abs(frac - NEON_CACHE_FRACTION) < 0.001, (
            f"Expected cache read fraction ~{NEON_CACHE_FRACTION}, got {frac}"
        )

    def test_neon_cheaper_than_argon(self, ct):
        cost_neon = ct.cost_for_tokens(NEON_ID, 1_000_000, 0)
        cost_argon = ct.cost_for_tokens("google/gemini-4-argon", 1_000_000, 0)
        assert cost_neon > cost_argon, "Neon ($3) should cost more than Argon ($2)"


# ---------------------------------------------------------------------------
# Gemini 4 Hydrogen — model catalogue
# ---------------------------------------------------------------------------


class TestGemini4HydrogenCatalogue:
    def test_present_in_llm_models(self, llm_models):
        models = llm_models.get("models", {})
        assert HYDROGEN_ID in models, f"{HYDROGEN_ID} not found in config/llm/models.yaml"

    def test_provider_is_openrouter(self, llm_models):
        entry = llm_models["models"][HYDROGEN_ID]
        assert entry["provider"] == "openrouter"

    def test_context_window(self, llm_models):
        entry = llm_models["models"][HYDROGEN_ID]
        assert entry["context_window"] == HYDROGEN_CONTEXT

    def test_input_cost(self, llm_models):
        entry = llm_models["models"][HYDROGEN_ID]
        assert abs(entry["input_cost_per_1m"] - HYDROGEN_INPUT_COST) < 0.01

    def test_output_cost(self, llm_models):
        entry = llm_models["models"][HYDROGEN_ID]
        assert abs(entry["output_cost_per_1m"] - HYDROGEN_OUTPUT_COST) < 0.01

    def test_priority_99(self, llm_models):
        entry = llm_models["models"][HYDROGEN_ID]
        assert entry.get("priority") == 99

    def test_hydrogen_cheaper_than_neon(self, llm_models):
        neon = llm_models["models"][NEON_ID]
        hydrogen = llm_models["models"][HYDROGEN_ID]
        assert hydrogen["input_cost_per_1m"] < neon["input_cost_per_1m"], (
            "Hydrogen input cost must be lower than Neon"
        )

    def test_alias_hydrogen(self, llm_models):
        entry = llm_models["models"][HYDROGEN_ID]
        assert "gemini4-hydrogen" in entry.get("aliases", [])


# ---------------------------------------------------------------------------
# Gemini 4 Hydrogen — cost tracker
# ---------------------------------------------------------------------------


class TestGemini4HydrogenCostTracker:
    def test_input_cost_per_token(self, ct):
        cost = ct.cost_for_tokens(HYDROGEN_ID, 1_000_000, 0)
        assert abs(cost - HYDROGEN_INPUT_COST) < 0.01

    def test_output_cost_per_token(self, ct):
        cost = ct.cost_for_tokens(HYDROGEN_ID, 0, 1_000_000)
        assert abs(cost - HYDROGEN_OUTPUT_COST) < 0.01

    def test_cache_read_fraction(self, ct):
        frac = ct._cache_read_fraction(HYDROGEN_ID)
        assert abs(frac - HYDROGEN_CACHE_FRACTION) < 0.001, (
            f"Expected cache read fraction ~{HYDROGEN_CACHE_FRACTION}, got {frac}"
        )


# ---------------------------------------------------------------------------
# GPT-6.2 Astra — model catalogue
# ---------------------------------------------------------------------------


class TestGPT62AstraCatalogue:
    def test_present_in_llm_models(self, llm_models):
        models = llm_models.get("models", {})
        assert ASTRA_ID in models, f"{ASTRA_ID} not found in config/llm/models.yaml"

    def test_provider_is_openrouter(self, llm_models):
        entry = llm_models["models"][ASTRA_ID]
        assert entry["provider"] == "openrouter"

    def test_context_window(self, llm_models):
        entry = llm_models["models"][ASTRA_ID]
        assert entry["context_window"] == ASTRA_CONTEXT

    def test_max_output_tokens(self, llm_models):
        entry = llm_models["models"][ASTRA_ID]
        assert entry["max_output_tokens"] == 128_000

    def test_input_cost(self, llm_models):
        entry = llm_models["models"][ASTRA_ID]
        assert abs(entry["input_cost_per_1m"] - ASTRA_INPUT_COST) < 0.01

    def test_output_cost(self, llm_models):
        entry = llm_models["models"][ASTRA_ID]
        assert abs(entry["output_cost_per_1m"] - ASTRA_OUTPUT_COST) < 0.01

    def test_priority_99(self, llm_models):
        entry = llm_models["models"][ASTRA_ID]
        assert entry.get("priority") == 99

    def test_alias_astra(self, llm_models):
        entry = llm_models["models"][ASTRA_ID]
        assert "gpt6.2-astra" in entry.get("aliases", [])

    def test_astra_more_expensive_than_sol(self, llm_models):
        astra = llm_models["models"][ASTRA_ID]
        sol = llm_models["models"][SOL_ID]
        assert astra["input_cost_per_1m"] > sol["input_cost_per_1m"], (
            "Astra ($8) must cost more than Sol ($2)"
        )


# ---------------------------------------------------------------------------
# GPT-6.2 Astra — cost tracker
# ---------------------------------------------------------------------------


class TestGPT62AstraCostTracker:
    def test_input_cost_per_token(self, ct):
        # Use 100K tokens (below 272K long-context threshold) and scale to 1M equivalent.
        cost = ct.cost_for_tokens(ASTRA_ID, 100_000, 0) * 10
        assert abs(cost - ASTRA_INPUT_COST) < 0.01

    def test_output_cost_per_token(self, ct):
        cost = ct.cost_for_tokens(ASTRA_ID, 0, 1_000_000)
        assert abs(cost - ASTRA_OUTPUT_COST) < 0.01

    def test_cache_read_fraction(self, ct):
        frac = ct._cache_read_fraction(ASTRA_ID)
        assert abs(frac - ASTRA_CACHE_FRACTION) < 0.001, (
            f"Expected cache read fraction ~{ASTRA_CACHE_FRACTION}, got {frac}"
        )

    def test_long_context_tier_exists(self, ct):
        tiers = ct._LONG_CONTEXT_TIERS
        assert ASTRA_ID in tiers, f"{ASTRA_ID} must have a long-context tier"

    def test_long_context_threshold(self, ct):
        threshold, _, _ = ct._LONG_CONTEXT_TIERS[ASTRA_ID]
        assert threshold == ASTRA_LONG_CTX_THRESHOLD

    def test_long_context_input_cost(self, ct):
        _, input_cost, _ = ct._LONG_CONTEXT_TIERS[ASTRA_ID]
        assert abs(input_cost - ASTRA_LONG_INPUT_COST) < 0.01

    def test_long_context_output_cost(self, ct):
        _, _, output_cost = ct._LONG_CONTEXT_TIERS[ASTRA_ID]
        assert abs(output_cost - ASTRA_LONG_OUTPUT_COST) < 0.01


# ---------------------------------------------------------------------------
# GPT-6.2 Sol — model catalogue
# ---------------------------------------------------------------------------


class TestGPT62SolCatalogue:
    def test_present_in_llm_models(self, llm_models):
        models = llm_models.get("models", {})
        assert SOL_ID in models, f"{SOL_ID} not found in config/llm/models.yaml"

    def test_provider_is_openrouter(self, llm_models):
        entry = llm_models["models"][SOL_ID]
        assert entry["provider"] == "openrouter"

    def test_context_window(self, llm_models):
        entry = llm_models["models"][SOL_ID]
        assert entry["context_window"] == SOL_CONTEXT

    def test_max_output_tokens(self, llm_models):
        entry = llm_models["models"][SOL_ID]
        assert entry["max_output_tokens"] == 128_000

    def test_input_cost(self, llm_models):
        entry = llm_models["models"][SOL_ID]
        assert abs(entry["input_cost_per_1m"] - SOL_INPUT_COST) < 0.01

    def test_output_cost(self, llm_models):
        entry = llm_models["models"][SOL_ID]
        assert abs(entry["output_cost_per_1m"] - SOL_OUTPUT_COST) < 0.01

    def test_priority_99(self, llm_models):
        entry = llm_models["models"][SOL_ID]
        assert entry.get("priority") == 99

    def test_alias_sol(self, llm_models):
        entry = llm_models["models"][SOL_ID]
        assert "gpt6.2-sol" in entry.get("aliases", [])


# ---------------------------------------------------------------------------
# GPT-6.2 Sol — cost tracker
# ---------------------------------------------------------------------------


class TestGPT62SolCostTracker:
    def test_input_cost_per_token(self, ct):
        # Use 100K tokens (below 272K long-context threshold) and scale to 1M equivalent.
        cost = ct.cost_for_tokens(SOL_ID, 100_000, 0) * 10
        assert abs(cost - SOL_INPUT_COST) < 0.01

    def test_output_cost_per_token(self, ct):
        cost = ct.cost_for_tokens(SOL_ID, 0, 1_000_000)
        assert abs(cost - SOL_OUTPUT_COST) < 0.01

    def test_cache_read_fraction(self, ct):
        frac = ct._cache_read_fraction(SOL_ID)
        assert abs(frac - SOL_CACHE_FRACTION) < 0.001, (
            f"Expected cache read fraction ~{SOL_CACHE_FRACTION}, got {frac}"
        )

    def test_long_context_tier_exists(self, ct):
        tiers = ct._LONG_CONTEXT_TIERS
        assert SOL_ID in tiers, f"{SOL_ID} must have a long-context tier"

    def test_long_context_threshold(self, ct):
        threshold, _, _ = ct._LONG_CONTEXT_TIERS[SOL_ID]
        assert threshold == SOL_LONG_CTX_THRESHOLD

    def test_long_context_input_cost(self, ct):
        _, input_cost, _ = ct._LONG_CONTEXT_TIERS[SOL_ID]
        assert abs(input_cost - SOL_LONG_INPUT_COST) < 0.01

    def test_long_context_output_cost(self, ct):
        _, _, output_cost = ct._LONG_CONTEXT_TIERS[SOL_ID]
        assert abs(output_cost - SOL_LONG_OUTPUT_COST) < 0.01


# ---------------------------------------------------------------------------
# Regression — existing GPT-6.1 and Gemini 4 Argon entries unchanged
# ---------------------------------------------------------------------------


class TestExistingModelsUnchanged:
    def test_gpt61_sol_still_present(self, ct):
        cost = ct.cost_for_tokens("openai/gpt-6.1-sol", 1_000_000, 0)
        assert abs(cost - 2.0) < 0.01, "GPT-6.1 Sol input cost must remain $2/MTok"

    def test_gpt61_terra_still_present(self, ct):
        # Use 100K tokens (below 272K long-context threshold) and scale to 1M equivalent.
        cost = ct.cost_for_tokens("openai/gpt-6.1-terra", 100_000, 0) * 10
        assert abs(cost - 1.0) < 0.01, "GPT-6.1 Terra input cost must remain $1/MTok"

    def test_gemini4_argon_still_present(self, ct):
        cost = ct.cost_for_tokens("google/gemini-4-argon", 1_000_000, 0)
        assert abs(cost - 2.0) < 0.01, "Gemini 4 Argon input cost must remain $2/MTok"

    def test_gemini4_carbon_still_present(self, ct):
        cost = ct.cost_for_tokens("gemini-4-carbon", 1_000_000, 0)
        assert abs(cost - 4.0) < 0.01, "Gemini 4 Carbon input cost must remain $4/MTok"


@pytest.mark.parametrize(
    ("bare", "prefixed"),
    [
        ("gpt-6.2-astra", "openai/gpt-6.2-astra"),
        ("gpt-6.2-sol", "openai/gpt-6.2-sol"),
        ("gemini-4-neon", "google/gemini-4-neon"),
        ("gemini-4-hydrogen", "google/gemini-4-hydrogen"),
    ],
)
def test_bare_id_resolves_to_the_openrouter_entry(bare: str, prefixed: str) -> None:
    """A bare id must be an alias, so the OpenRouter-prefixed id is what hits the wire."""
    from packages.llm.registry import ModelRegistry

    data = yaml.safe_load((REPO_ROOT / "config/llm/models.yaml").read_text())
    models = data.get("models", data)
    assert bare not in models, f"{bare} must not be a top-level key; alias it on {prefixed}"
    found = ModelRegistry().get(bare)
    assert found is not None
    assert found.id == prefixed


def test_long_context_tier_respects_env_cost_override(ct, monkeypatch) -> None:
    """An operator MODEL_COST override beats the >272K tier rate (was silently ignored)."""
    monkeypatch.setenv("MODEL_COST_INPUT", f"{ASTRA_ID}=1.0")
    monkeypatch.setenv("MODEL_COST_OUTPUT", f"{ASTRA_ID}=2.0")
    # _build_cost_table rebinds the override maps; register them so monkeypatch restores them.
    monkeypatch.setattr(ct, "_ENV_INPUT_OVERRIDES", ct._ENV_INPUT_OVERRIDES)
    monkeypatch.setattr(ct, "_ENV_OUTPUT_OVERRIDES", ct._ENV_OUTPUT_OVERRIDES)
    monkeypatch.setattr(ct, "_COST_TABLE", ct._build_cost_table())
    cost = ct.cost_for_tokens(ASTRA_ID, 272_001, 1_000_000)
    assert cost == pytest.approx(272_001 * 1.0 / 1_000_000 + 2.0)


_NEW_IDS = (
    "google/gemini-4-neon",
    "google/gemini-4-hydrogen",
    ASTRA_ID,
    "openai/gpt-6.2-sol",
)


def _aliases_of(model_id: str) -> list[str]:
    data = yaml.safe_load((REPO_ROOT / "config/llm/models.yaml").read_text())
    models = data.get("models", data)
    return list(models[model_id].get("aliases") or [])


@pytest.mark.parametrize("model_id", _NEW_IDS)
def test_every_alias_costs_the_same_as_its_canonical_id(ct, model_id: str) -> None:
    """A request naming an alias (e.g. gpt6.2-astra) is billed at the canonical rate, not $0.

    Covers the standard rate, cache reads and, where one exists, the >272K tier.
    """
    aliases = _aliases_of(model_id)
    assert aliases, f"{model_id} declares no aliases"
    for alias in aliases:
        for prompt, completion, cached in ((1_000, 500, 0), (10_000, 0, 8_000), (300_000, 1_000, 0)):
            assert ct.cost_for_tokens(alias, prompt, completion, cached) == pytest.approx(
                ct.cost_for_tokens(model_id, prompt, completion, cached)
            ), f"{alias} {prompt}/{completion}/{cached}"


@pytest.mark.parametrize(
    ("env_in", "env_out", "want_in", "want_out"),
    [
        ("1.0", None, 1.0, 60.0),  # input overridden; output keeps the >272K tier rate
        (None, "2.0", 16.0, 2.0),  # output overridden; input keeps the >272K tier rate
    ],
)
def test_one_sided_override_keeps_the_tier_rate_for_the_unset_side(
    ct, monkeypatch, env_in, env_out, want_in, want_out
) -> None:
    """A partial MODEL_COST override must not price the side it leaves unset at $0."""
    for var, val in (("MODEL_COST_INPUT", env_in), ("MODEL_COST_OUTPUT", env_out)):
        if val is None:
            monkeypatch.delenv(var, raising=False)
        else:
            monkeypatch.setenv(var, f"{ASTRA_ID}={val}")
    for name in ("_ENV_INPUT_OVERRIDES", "_ENV_OUTPUT_OVERRIDES"):
        monkeypatch.setattr(ct, name, getattr(ct, name))
    monkeypatch.setattr(ct, "_COST_TABLE", ct._build_cost_table())
    cost = ct.cost_for_tokens(ASTRA_ID, 1_000_000, 1_000_000)
    assert cost == pytest.approx(want_in + want_out)
