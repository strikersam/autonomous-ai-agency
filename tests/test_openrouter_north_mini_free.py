"""OpenRouter's free North Mini Code is retired from every catalogue.

Production logged on 2026-12-05 08:16 UTC: ``openrouter HTTP 404:
cohere/north-mini-code:free is no longer available on OpenRouter: no provider
serves this model anymore``. Each brain call spent one of its six attempts on
it. Regression guard: the id must not come back into the gateway catalogue,
the brain candidates, the presets, the router registry or the price table.
"""
from __future__ import annotations

from pathlib import Path

from packages.llm.config import load_config
from packages.llm.registry import ModelRegistry

RETIRED_ID = "cohere/north-mini-code:free"

# The bundled catalogue, not LLM_CONFIG_DIR: an operator override must not change this result.
REPO_LLM_CONFIG = Path(__file__).resolve().parent.parent / "config" / "llm"


def test_gateway_catalogue_no_longer_offers_it():
    reg = ModelRegistry(load_config(REPO_LLM_CONFIG))
    assert reg.get(RETIRED_ID) is None
    served = reg.candidates(allow_paid=False, require_tools=True)
    assert RETIRED_ID not in {m.id for m in served}
    assert [m.id for m in served if not m.is_free and not m.paid_opt_in] == []


def test_brain_candidates_presets_and_north_map_drop_it():
    from packages.ai.brain_config import (
        PROVIDER_CANDIDATES,
        PROVIDER_PRESETS,
        north_mini_code_model_for,
    )

    assert RETIRED_ID not in PROVIDER_CANDIDATES["openrouter"]
    assert RETIRED_ID not in PROVIDER_PRESETS["openrouter"].values()
    assert north_mini_code_model_for("openrouter") is None


def test_router_registry_and_price_table_drop_it():
    from packages.ai import cost_tracker
    from router.registry import get_registry

    assert RETIRED_ID not in get_registry()
    tables = [v for v in vars(cost_tracker).values() if isinstance(v, dict)]
    assert all(RETIRED_ID not in t for t in tables)
