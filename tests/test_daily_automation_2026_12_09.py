"""Regression tests for daily automation 2026-12-09.

Covers three improvements shipped in routine/daily-2026-12-09:

1. Anthropic cache-write pricing: cost_for_tokens / record_usage now accept
   ``cache_write_tokens`` and charge them at the provider's write-side premium
   (1.25× input rate for Anthropic Claude models, 1.0× for others).

2. gen_ai.request.model tracing attribute: traced_chat_completion accepts an
   optional ``request_model`` parameter and records it on the span.

3. price_tables / cost_tracker: _CACHE_WRITE_MULTIPLIERS is re-exported from
   cost_tracker alongside the existing tables.
"""
from __future__ import annotations

import pytest


# ── 1. Cache-write pricing ────────────────────────────────────────────────────

class TestCacheWritePricing:
    def test_anthropic_write_premium_applied(self):
        """Cache-write tokens on a Claude model cost 1.25× the input rate."""
        from packages.ai.cost_tracker import cost_for_tokens, clear_stats
        clear_stats()
        # claude-sonnet-5-5: $2/MTok input → cache write should be $2.50/MTok
        cost = cost_for_tokens("claude-sonnet-5-5", 1_000_000, 0, 0, 1_000_000)
        assert abs(cost - 2.50) < 0.001

    def test_no_write_premium_for_non_anthropic_model(self):
        """Non-Anthropic models have no write premium (write mult = 1.0)."""
        from packages.ai.cost_tracker import cost_for_tokens
        cost_with_writes = cost_for_tokens("meta/llama-3.3-70b-instruct", 1_000_000, 0, 0, 1_000_000)
        cost_no_writes = cost_for_tokens("meta/llama-3.3-70b-instruct", 1_000_000, 0)
        assert abs(cost_with_writes - cost_no_writes) < 1e-9

    def test_write_premium_separates_from_read_discount(self):
        """Write premium and read discount apply to their own token buckets."""
        from packages.ai.cost_tracker import cost_for_tokens
        # Sonnet 5.5: input $2, read 5% = $0.10, write 1.25× = $2.50
        # 1000 plain + 500 write + 500 read tokens, 100 output
        cost = cost_for_tokens("claude-sonnet-5-5", 2000, 100, 500, 500)
        expected = (1000 * 2 + 500 * 2.5 + 500 * 0.1 + 100 * 10) / 1_000_000
        assert abs(cost - expected) < 1e-9

    def test_write_tokens_clamped_to_prompt(self):
        """cache_write_tokens > prompt_tokens is clamped, never raises."""
        from packages.ai.cost_tracker import cost_for_tokens
        # 100 prompt, 200 write (exceeds) — clamps to 100 write, 0 plain
        cost = cost_for_tokens("claude-sonnet-5-5", 100, 0, 0, 200)
        expected = 100 * 2.50 / 1_000_000  # clamped to 100 write tokens
        assert abs(cost - expected) < 1e-9

    def test_record_usage_accepts_cache_write_tokens(self):
        """record_usage stores cache_write_tokens in the model entry."""
        from packages.ai.cost_tracker import record_usage, clear_stats, get_stats
        clear_stats()
        record_usage(
            "claude-opus-5-5",
            provider_id="anthropic",
            prompt_tokens=1000,
            completion_tokens=50,
            cached_tokens=100,
            cache_write_tokens=200,
        )
        stats = get_stats()["models"]["claude-opus-5-5"]
        assert stats["cache_write_tokens"] == 200
        assert stats["cached_tokens"] == 100

    def test_record_usage_cost_includes_write_premium(self):
        """record_usage computed cost accounts for the 1.25× write premium."""
        from packages.ai.cost_tracker import record_usage, clear_stats, get_stats
        clear_stats()
        record_usage(
            "claude-sonnet-5-5",
            prompt_tokens=2000,
            completion_tokens=0,
            cached_tokens=0,
            cache_write_tokens=2000,
        )
        stats = get_stats()["models"]["claude-sonnet-5-5"]
        # 2000 write tokens at $2.50/MTok
        expected = 2000 * 2.50 / 1_000_000
        assert abs(stats["estimated_cost_usd"] - expected) < 1e-10

    def test_zero_write_tokens_unchanged_cost(self):
        """Passing cache_write_tokens=0 produces the same result as not passing it."""
        from packages.ai.cost_tracker import cost_for_tokens
        cost_implicit = cost_for_tokens("claude-sonnet-5-5", 1000, 100)
        cost_explicit = cost_for_tokens("claude-sonnet-5-5", 1000, 100, 0, 0)
        assert cost_implicit == cost_explicit


# ── 2. gen_ai.request.model tracing attribute ─────────────────────────────────

def _make_fake_otel_tracer():
    """Return (fake_span, fake_tracer_module) for patching services.otel_tracing."""
    from unittest.mock import MagicMock
    fake_span = MagicMock()
    fake_tracer = MagicMock()
    fake_tracer.start_span.return_value = fake_span
    fake_otel = MagicMock()
    fake_otel.get_tracer.return_value = fake_tracer
    return fake_span, fake_otel


class TestRequestModelTracing:
    def test_request_model_set_on_span_when_provided(self):
        """traced_chat_completion sets gen_ai.request.model when request_model is given."""
        import asyncio
        import sys
        from unittest.mock import AsyncMock, patch

        fake_span, fake_otel = _make_fake_otel_tracer()
        fake_result = AsyncMock()
        fake_result.model = "claude-sonnet-5-5"
        fake_result.provider.provider_id = "anthropic"
        fake_result.cache_hit = False
        fake_result.attempts = []
        fake_result.response.json.return_value = {}

        with patch.dict(sys.modules, {"services.otel_tracing": fake_otel}):
            from packages.ai.llm_tracing import traced_chat_completion
            result = asyncio.get_event_loop().run_until_complete(
                traced_chat_completion(
                    AsyncMock(return_value=fake_result),
                    request_model="claude-fable-5-2",
                )
            )

        assert result is fake_result
        set_calls = [
            call for call in fake_span.set_attribute.call_args_list
            if call[0][0] == "gen_ai.request.model"
        ]
        assert set_calls, "gen_ai.request.model not set on the span"
        assert set_calls[0][0][1] == "claude-fable-5-2"

    def test_request_model_omitted_when_none(self):
        """traced_chat_completion does not set gen_ai.request.model when not given."""
        import asyncio
        import sys
        from unittest.mock import AsyncMock, patch

        fake_span, fake_otel = _make_fake_otel_tracer()
        fake_result = AsyncMock()
        fake_result.model = "claude-sonnet-5-5"
        fake_result.provider.provider_id = "anthropic"
        fake_result.cache_hit = False
        fake_result.attempts = []
        fake_result.response.json.return_value = {}

        with patch.dict(sys.modules, {"services.otel_tracing": fake_otel}):
            from packages.ai.llm_tracing import traced_chat_completion
            asyncio.get_event_loop().run_until_complete(
                traced_chat_completion(AsyncMock(return_value=fake_result))
            )

        set_attr_keys = [call[0][0] for call in fake_span.set_attribute.call_args_list]
        assert "gen_ai.request.model" not in set_attr_keys


# ── 3. _CACHE_WRITE_MULTIPLIERS re-exported from cost_tracker ─────────────────

class TestCacheWriteMultipliersExported:
    def test_exported_from_cost_tracker(self):
        """_CACHE_WRITE_MULTIPLIERS is importable from packages.ai.cost_tracker."""
        from packages.ai.cost_tracker import _CACHE_WRITE_MULTIPLIERS
        assert isinstance(_CACHE_WRITE_MULTIPLIERS, tuple)
        assert len(_CACHE_WRITE_MULTIPLIERS) > 0

    def test_exported_from_price_tables(self):
        """_CACHE_WRITE_MULTIPLIERS is importable from packages.ai.price_tables."""
        from packages.ai.price_tables import _CACHE_WRITE_MULTIPLIERS
        assert any(prefix == "claude-" for prefix, _ in _CACHE_WRITE_MULTIPLIERS)

    def test_claude_prefix_multiplier_is_1_25(self):
        """The 'claude-' prefix maps to the 5-min write rate of 1.25×."""
        from packages.ai.price_tables import _CACHE_WRITE_MULTIPLIERS
        claude_entry = next(
            (mult for prefix, mult in _CACHE_WRITE_MULTIPLIERS if prefix == "claude-"),
            None,
        )
        assert claude_entry == 1.25


# ── 4. cache_write_tokens helper in usage_tokens ─────────────────────────────

class TestCacheWriteTokensHelper:
    def test_reads_cache_creation_input_tokens(self):
        """cache_write_tokens() extracts cache_creation_input_tokens from an Anthropic usage block."""
        from packages.ai.usage_tokens import cache_write_tokens
        usage = {"input_tokens": 100, "cache_creation_input_tokens": 300, "output_tokens": 50}
        assert cache_write_tokens(usage) == 300

    def test_returns_zero_for_missing_field(self):
        """cache_write_tokens() returns 0 when the field is absent (non-Anthropic provider)."""
        from packages.ai.usage_tokens import cache_write_tokens
        assert cache_write_tokens({"prompt_tokens": 100, "completion_tokens": 50}) == 0

    def test_returns_zero_for_none_value(self):
        """cache_write_tokens() returns 0 for null/None values."""
        from packages.ai.usage_tokens import cache_write_tokens
        assert cache_write_tokens({"cache_creation_input_tokens": None}) == 0
