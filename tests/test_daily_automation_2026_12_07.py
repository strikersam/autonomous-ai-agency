"""Regression tests for daily automation 2026-12-07.

Change: extracted static price tables from packages/ai/cost_tracker.py into
packages/ai/price_tables.py to keep cost_tracker.py under the 800-line rule (rule 28).
"""
from __future__ import annotations

from pathlib import Path

import packages.ai.cost_tracker as ct
from packages.ai.price_tables import (
    _CACHE_READ_FRACTIONS,
    _DEFAULT_COST_TABLE,
    _LONG_CONTEXT_TIERS,
)


ROOT = Path(__file__).resolve().parents[1]


class TestRule28LineLimit:
    def test_cost_tracker_under_800_lines(self):
        lines = len((ROOT / "packages/ai/cost_tracker.py").read_text().splitlines())
        assert lines < 800, f"cost_tracker.py has {lines} lines (rule 28 limit: 800)"

    def test_price_tables_under_800_lines(self):
        lines = len((ROOT / "packages/ai/price_tables.py").read_text().splitlines())
        assert lines < 800, f"price_tables.py has {lines} lines (rule 28 limit: 800)"


class TestBackwardCompatibility:
    """Ensure cost_tracker re-exports the extracted names so existing callers work."""

    def test_default_cost_table_accessible_via_cost_tracker(self):
        assert ct._DEFAULT_COST_TABLE is _DEFAULT_COST_TABLE

    def test_cache_read_fractions_accessible_via_cost_tracker(self):
        assert ct._CACHE_READ_FRACTIONS is _CACHE_READ_FRACTIONS

    def test_long_context_tiers_accessible_via_cost_tracker(self):
        assert ct._LONG_CONTEXT_TIERS is _LONG_CONTEXT_TIERS

    def test_default_cost_table_non_empty(self):
        assert len(_DEFAULT_COST_TABLE) > 50

    def test_cache_read_fractions_non_empty(self):
        assert len(_CACHE_READ_FRACTIONS) > 10

    def test_long_context_tiers_non_empty(self):
        assert len(_LONG_CONTEXT_TIERS) > 0


class TestCostForTokensStillWorks:
    def test_known_model_priced(self):
        cost = ct.cost_for_tokens("claude-sonnet-5-5", 1_000_000, 0)
        assert cost > 0.0

    def test_unknown_model_zero(self):
        assert ct.cost_for_tokens("totally-unknown-model-xyz", 1_000_000, 1_000_000) == 0.0

    def test_cached_tokens_cheaper(self):
        full = ct.cost_for_tokens("claude-sonnet-5-5", 1_000_000, 0, cached_tokens=0)
        with_cache = ct.cost_for_tokens("claude-sonnet-5-5", 1_000_000, 0, cached_tokens=500_000)
        assert with_cache < full

    def test_price_tables_module_importable_directly(self):
        import packages.ai.price_tables as pt  # noqa: F401
        assert hasattr(pt, "_DEFAULT_COST_TABLE")
        assert hasattr(pt, "_CACHE_READ_FRACTIONS")
        assert hasattr(pt, "_LONG_CONTEXT_TIERS")

    def test_cache_write_extra_accepted(self):
        """cache_write_extra parameter (PR #2120) survives the extraction."""
        base = ct.cost_for_tokens("claude-sonnet-5-5", 1_000_000, 0, cache_write_extra=0.0)
        with_extra = ct.cost_for_tokens("claude-sonnet-5-5", 1_000_000, 0, cache_write_extra=100_000.0)
        assert with_extra > base
