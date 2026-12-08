"""Regression tests for Anthropic prompt-cache write pricing (1.25× surcharge).

Anthropic charges cache writes at 1.25× the standard input rate for a 5-minute TTL
(and higher for longer TTLs).  The old code rolled cache_creation_input_tokens into
the prompt total and priced them at 1×, understating the cost.

These tests fail on the previous cost_tracker.py (before this fix) and pass after.
"""
from __future__ import annotations

import pytest


def test_cache_write_tokens_add_25pct_surcharge():
    """10 write tokens cost 1.25× a plain input token of the same model."""
    from packages.ai.cost_tracker import cost_for_tokens

    model = "claude-sonnet-5-5"
    plain = cost_for_tokens(model, 10, 0, 0, 0)
    with_write = cost_for_tokens(model, 10, 0, 0, 10)
    # write tokens replace plain tokens, so the write cost = plain * 1.25
    # net change = (1.25 - 1.0) × input_rate × write_tokens
    if plain == 0.0:
        pytest.skip("claude-sonnet-5-5 not in cost table — free tier test skipped")
    assert with_write == pytest.approx(plain * 1.25, rel=1e-6)


def test_zero_cache_writes_unchanged():
    """cache_write_tokens=0 must not change the cost (backward compat)."""
    from packages.ai.cost_tracker import cost_for_tokens

    for model in ("claude-sonnet-4-6", "gpt-4o-mini", "meta/llama-3.3-70b-instruct"):
        c1 = cost_for_tokens(model, 500, 100, 50)
        c2 = cost_for_tokens(model, 500, 100, 50, 0)
        assert c1 == pytest.approx(c2), f"model={model}"


def test_write_plus_read_tokens_priced_separately():
    """A call with both reads and writes prices each bucket at the correct rate."""
    from packages.ai.cost_tracker import cost_for_tokens

    model = "claude-opus-5-5"
    costs = None
    from packages.ai.cost_tracker import _COST_TABLE
    if model not in _COST_TABLE:
        # fall back to any Anthropic model in table
        model = next((m for m in _COST_TABLE if m.startswith("claude-")), None)
    if model is None:
        pytest.skip("No Anthropic model in cost table")

    input_rate = _COST_TABLE[model][0]  # USD per million
    # 1000 prompt, 400 cached, 200 writes → 400 plain, 400 reads, 200 writes
    cost = cost_for_tokens(model, 1000, 0, 400, 200)
    plain = 400 * input_rate / 1_000_000
    reads_frac = None
    from packages.ai.cost_tracker import _cache_read_fraction
    reads_frac = _cache_read_fraction(model)
    reads = 400 * input_rate * reads_frac / 1_000_000
    writes = 200 * input_rate * 1.25 / 1_000_000
    assert cost == pytest.approx(plain + reads + writes, rel=1e-6)


def test_usage_counts_returns_cache_write_for_anthropic():
    """usage_counts with anthropic=True now returns a 5-tuple including cache_write."""
    from packages.ai.cost_tracker import usage_counts

    usage = {
        "input_tokens": 50,
        "completion_tokens": 20,
        "total_tokens": 70,
        "cache_read_input_tokens": 400,
        "cache_creation_input_tokens": 150,
    }
    prompt, completion, cached, total, cache_write = usage_counts(usage, anthropic=True)
    assert prompt == 600          # 50 + 400 + 150
    assert cached == 400
    assert cache_write == 150
    assert completion == 20


def test_usage_counts_non_anthropic_cache_write_is_zero():
    """Non-Anthropic providers always return cache_write=0."""
    from packages.ai.cost_tracker import usage_counts

    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 200,
        "total_tokens": 1200,
        "cache_creation_input_tokens": 999,  # would be non-zero if Anthropic
    }
    *_, cache_write = usage_counts(usage, anthropic=False)
    assert cache_write == 0


def test_record_usage_accepts_cache_write_tokens():
    """record_usage must accept the new kwarg without raising."""
    from packages.ai.cost_tracker import clear_stats, record_usage

    clear_stats()
    record_usage(
        "claude-sonnet-4-6",
        provider_id="anthropic",
        prompt_tokens=100,
        completion_tokens=20,
        cached_tokens=50,
        cache_write_tokens=30,
        tag="test",
    )
    # Must complete without error; cost accounting is best-effort.


def test_malformed_cache_write_in_usage_does_not_raise():
    """Junk cache_creation count must still return 0, not raise."""
    from packages.ai.usage_tokens import anthropic_cache_write_tokens

    for bad in (None, "many", -5, float("inf"), [1], {"a": 1}):
        result = anthropic_cache_write_tokens({"cache_creation_input_tokens": bad})
        assert isinstance(result, int) and result >= 0, f"bad={bad!r}"
