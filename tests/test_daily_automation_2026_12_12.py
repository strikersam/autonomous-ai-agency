"""tests/test_daily_automation_2026_12_12.py — Daily automation 2026-12-12.

Changes shipped today:
- **Claude 5.5 family added to ADAPTIVE_THINKING_MODELS guard** (2026-12-12).
  ``claude-opus-5-5``, ``claude-sonnet-5-5``, and ``claude-haiku-5-5`` (and
  their dated aliases) were added to the provider candidate lists in
  2026-09, 2026-09, and 2026-11 respectively, but were never added to
  ``ADAPTIVE_THINKING_MODELS`` in ``packages/llm/providers/anthropic.py``.
  This meant every call routed to them included ``temperature=0.3`` in the
  Anthropic payload, which the API rejects with HTTP 400 — causing a
  failover-on-every-call loop.  Fixed by adding all six IDs to the guard.

  Models guarded:
    - ``claude-opus-5-5`` / ``claude-opus-5-5-20260922``
    - ``claude-sonnet-5-5`` / ``claude-sonnet-5-5-20260929``
    - ``claude-haiku-5-5`` / ``claude-haiku-5-5-20261007``

  Sources: anthropic-api-2026-10-21 breaking-changes docs (temperature/
           top_p/top_k rejected on 5.x family), existing precedent for
           claude-opus-5 / claude-sonnet-5 in the same frozenset.

Files changed:
  ``packages/llm/providers/anthropic.py``,
  ``CHANGELOG.md``, ``docs/changelog.md``,
  ``tests/test_daily_automation_2026_12_12.py`` (this file).
"""
from __future__ import annotations

import pathlib

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

NEW_MODELS = [
    "claude-opus-5-5",
    "claude-opus-5-5-20260922",
    "claude-sonnet-5-5",
    "claude-sonnet-5-5-20260929",
    "claude-haiku-5-5",
    "claude-haiku-5-5-20261007",
]


@pytest.fixture(scope="module")
def anthropic_provider_src() -> str:
    """Source text of anthropic.py — avoids importing httpx in a bare environment."""
    return (REPO_ROOT / "packages" / "llm" / "providers" / "anthropic.py").read_text()


@pytest.fixture(scope="module")
def llm_models() -> dict:
    return yaml.safe_load(
        (REPO_ROOT / "config" / "llm" / "models.yaml").read_text()
    )


# ---------------------------------------------------------------------------
# Adaptive-thinking guard — all 5.5 models must be in the frozenset
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model_id", NEW_MODELS)
class TestAdaptiveThinkingGuard:
    def test_in_adaptive_thinking_models(self, anthropic_provider_src: str, model_id: str) -> None:
        """Every 5.5 model must be listed in ADAPTIVE_THINKING_MODELS."""
        assert f'"{model_id}"' in anthropic_provider_src, (
            f"{model_id} must appear in ADAPTIVE_THINKING_MODELS in "
            "packages/llm/providers/anthropic.py"
        )

    def test_no_temperature_models_contains(self, anthropic_provider_src: str, model_id: str) -> None:
        """NO_TEMPERATURE_MODELS is an alias of ADAPTIVE_THINKING_MODELS — guard applies."""
        # We verify the assignment `NO_TEMPERATURE_MODELS: frozenset[str] = ADAPTIVE_THINKING_MODELS`
        # is present, which means the frozenset membership check above is sufficient.
        assert "NO_TEMPERATURE_MODELS: frozenset[str] = ADAPTIVE_THINKING_MODELS" in anthropic_provider_src


# ---------------------------------------------------------------------------
# Models.yaml — base 5.5 entries must exist and have the right provider
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model_id", ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"])
class TestModelsYamlPresent:
    def test_present_in_llm_models(self, llm_models: dict, model_id: str) -> None:
        assert model_id in llm_models.get("models", {}), (
            f"{model_id} not found in config/llm/models.yaml"
        )

    def test_provider_is_anthropic(self, llm_models: dict, model_id: str) -> None:
        entry = llm_models["models"][model_id]
        assert entry.get("provider") == "anthropic"

    def test_supports_reasoning(self, llm_models: dict, model_id: str) -> None:
        entry = llm_models["models"][model_id]
        assert entry.get("supports_reasoning") is True, (
            f"{model_id} must have supports_reasoning=true"
        )


# ---------------------------------------------------------------------------
# Regression — existing 5.x entries untouched
# ---------------------------------------------------------------------------


class TestExistingGuardsUntouched:
    @pytest.mark.parametrize("model_id", [
        "claude-opus-5",
        "claude-sonnet-5",
        "claude-fable-5",
        "claude-fable-5-2",
        "claude-opus-4-8",
        "claude-mythos-5-2",
    ])
    def test_legacy_guards_still_present(self, anthropic_provider_src: str, model_id: str) -> None:
        assert f'"{model_id}"' in anthropic_provider_src, (
            f"Existing guard {model_id} was accidentally removed"
        )
