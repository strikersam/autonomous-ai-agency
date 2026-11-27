"""
Daily automation 2026-11-27: GPT-6.2 Astra, GPT-6.2 Sol and Qwen4-Max
declared in model catalogue.

Sources reviewed:
  - explainx.ai/blog/openai-gpt-6-2-astra-sol-launch-pricing-benchmarks-november-2026
  - computingforgeeks.com/gpt-6-2-astra-sol-pricing-api
  - goremy.ai/blog/articles/gpt-6-2-astra-sol-api-pricing
  - openrouter.ai/qwen/qwen4-max
  - llmreference.com/model/qwen4-max/openrouter
  - popularaitools.ai/llm-pricing-calculator/qwen/qwen4-max
  Date: 2026-11-27
"""
from __future__ import annotations

import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from packages.ai.cost_tracker import cost_for_tokens


# ---------------------------------------------------------------------------
# GPT-6.2 Astra
# ---------------------------------------------------------------------------


def test_gpt62_astra_direct_cost():
    # Use 100K tokens (below 272K long-context threshold) to test standard rate.
    cost = cost_for_tokens("gpt-6.2-astra", 100_000, 0, 0)
    assert abs(cost - 0.80) < 0.001, f"Expected $0.80 for 100K input tokens, got {cost}"


def test_gpt62_astra_output_cost():
    cost = cost_for_tokens("gpt-6.2-astra", 0, 1_000_000, 0)
    assert abs(cost - 40.0) < 0.01, f"Expected $40.00 output MTok, got {cost}"


def test_gpt62_astra_openrouter_cost():
    # 100K prompt + 100K completion at standard rates: $0.80 + $4.00 = $4.80
    cost = cost_for_tokens("openai/gpt-6.2-astra", 100_000, 100_000, 0)
    assert abs(cost - 4.80) < 0.001, f"Expected $4.80 combined, got {cost}"


def test_gpt62_astra_cache_discount():
    # cached_tokens is a subset of prompt_tokens.
    full = cost_for_tokens("gpt-6.2-astra", 100_000, 0, 0)
    cached = cost_for_tokens("gpt-6.2-astra", 100_000, 0, 100_000)
    ratio = cached / full
    assert abs(ratio - 0.05) < 0.001, f"Cache fraction should be 5 %, got {ratio:.4f}"


def test_gpt62_astra_long_context_tier():
    """Above 272K tokens the long-context rate ($16/$60) applies."""
    cost = cost_for_tokens("gpt-6.2-astra", 300_000, 0, 0)
    expected = (300_000 / 1_000_000) * 16.0
    assert abs(cost - expected) < 0.01, f"Expected long-ctx cost {expected:.4f}, got {cost:.4f}"


def test_gpt62_astra_long_context_output():
    cost = cost_for_tokens("gpt-6.2-astra", 300_000, 50_000, 0)
    expected = (300_000 / 1_000_000) * 16.0 + (50_000 / 1_000_000) * 60.0
    assert abs(cost - expected) < 0.01, f"Expected {expected:.4f}, got {cost:.4f}"


def test_gpt62_astra_short_context_uses_standard_rate():
    cost = cost_for_tokens("gpt-6.2-astra", 100_000, 0, 0)
    expected = (100_000 / 1_000_000) * 8.0
    assert abs(cost - expected) < 0.001, f"Expected standard rate {expected:.4f}, got {cost:.4f}"


# ---------------------------------------------------------------------------
# GPT-6.2 Sol
# ---------------------------------------------------------------------------


def test_gpt62_sol_direct_cost():
    # Use 100K tokens (below 272K long-context threshold) to test standard rate.
    cost = cost_for_tokens("gpt-6.2-sol", 100_000, 0, 0)
    assert abs(cost - 0.20) < 0.001, f"Expected $0.20 for 100K input tokens, got {cost}"


def test_gpt62_sol_output_cost():
    cost = cost_for_tokens("gpt-6.2-sol", 0, 1_000_000, 0)
    assert abs(cost - 10.0) < 0.01, f"Expected $10.00 output MTok, got {cost}"


def test_gpt62_sol_openrouter_cost():
    # 100K prompt + 100K completion at standard rates: $0.20 + $1.00 = $1.20
    cost = cost_for_tokens("openai/gpt-6.2-sol", 100_000, 100_000, 0)
    assert abs(cost - 1.20) < 0.001, f"Expected $1.20 combined, got {cost}"


def test_gpt62_sol_cache_discount():
    full = cost_for_tokens("gpt-6.2-sol", 100_000, 0, 0)
    cached = cost_for_tokens("gpt-6.2-sol", 100_000, 0, 100_000)
    ratio = cached / full
    assert abs(ratio - 0.05) < 0.001, f"Cache fraction should be 5 %, got {ratio:.4f}"


def test_gpt62_sol_long_context_tier():
    cost = cost_for_tokens("gpt-6.2-sol", 300_000, 0, 0)
    expected = (300_000 / 1_000_000) * 4.0
    assert abs(cost - expected) < 0.01, f"Expected long-ctx cost {expected:.4f}, got {cost:.4f}"


def test_gpt62_sol_long_context_output():
    cost = cost_for_tokens("gpt-6.2-sol", 300_000, 50_000, 0)
    expected = (300_000 / 1_000_000) * 4.0 + (50_000 / 1_000_000) * 15.0
    assert abs(cost - expected) < 0.01, f"Expected {expected:.4f}, got {cost:.4f}"


# ---------------------------------------------------------------------------
# Qwen4-Max
# ---------------------------------------------------------------------------


def test_qwen4max_direct_cost():
    cost = cost_for_tokens("qwen4-max", 1_000_000, 0, 0)
    assert abs(cost - 1.50) < 0.01, f"Expected $1.50 input MTok, got {cost}"


def test_qwen4max_output_cost():
    cost = cost_for_tokens("qwen4-max", 0, 1_000_000, 0)
    assert abs(cost - 4.50) < 0.01, f"Expected $4.50 output MTok, got {cost}"


def test_qwen4max_openrouter_cost():
    cost = cost_for_tokens("qwen/qwen4-max", 1_000_000, 1_000_000, 0)
    assert abs(cost - 6.0) < 0.01, f"Expected $6.00 combined MTok, got {cost}"


def test_qwen4max_cache_discount():
    full = cost_for_tokens("qwen4-max", 100_000, 0, 0)
    cached = cost_for_tokens("qwen4-max", 100_000, 0, 100_000)
    ratio = cached / full
    assert abs(ratio - 0.05) < 0.001, f"Cache fraction should be 5 %, got {ratio:.4f}"


def test_qwen4max_openrouter_cache_discount():
    full = cost_for_tokens("qwen/qwen4-max", 100_000, 0, 0)
    cached = cost_for_tokens("qwen/qwen4-max", 100_000, 0, 100_000)
    ratio = cached / full
    assert abs(ratio - 0.05) < 0.001, f"OpenRouter cache fraction should be 5 %, got {ratio:.4f}"


# ---------------------------------------------------------------------------
# Catalogue consistency: new ids appear in both tables
# ---------------------------------------------------------------------------


def test_new_models_in_cost_table():
    from packages.ai.cost_tracker import _DEFAULT_COST_TABLE

    new_ids = [
        "gpt-6.2-astra",
        "openai/gpt-6.2-astra",
        "gpt-6.2-sol",
        "openai/gpt-6.2-sol",
        "qwen4-max",
        "qwen/qwen4-max",
    ]
    for mid in new_ids:
        assert mid in _DEFAULT_COST_TABLE, f"Missing from cost table: {mid}"


def test_new_models_in_cache_fractions():
    from packages.ai.cost_tracker import _CACHE_READ_FRACTIONS

    prefixes = {p for p, _ in _CACHE_READ_FRACTIONS}
    # qwen/qwen4-max is covered by the qwen/qwen4-max specific entry
    # (placed before the general qwen/ rule).
    for mid in ("gpt-6.2-astra", "openai/gpt-6.2-astra",
                "gpt-6.2-sol", "openai/gpt-6.2-sol",
                "qwen4-max", "qwen/qwen4-max"):
        assert mid in prefixes, f"Missing from cache fractions: {mid}"


def test_gpt62_models_in_long_context_tiers():
    from packages.ai.cost_tracker import _LONG_CONTEXT_TIERS

    for mid in ("gpt-6.2-astra", "openai/gpt-6.2-astra",
                "gpt-6.2-sol", "openai/gpt-6.2-sol"):
        assert mid in _LONG_CONTEXT_TIERS, f"Missing from long-context tiers: {mid}"


def test_gpt62_cheaper_than_gpt61_astra():
    """GPT-6.2 Astra should be cheaper than original GPT-6 Astra at standard context."""
    # Use 100K tokens (< 272K) to compare standard rates only.
    old = cost_for_tokens("gpt-6-astra", 100_000, 100_000, 0)
    new = cost_for_tokens("gpt-6.2-astra", 100_000, 100_000, 0)
    assert new < old, f"GPT-6.2 Astra ({new}) should cost less than GPT-6 Astra ({old})"


def test_gpt62_sol_same_rate_as_gpt61_sol():
    """GPT-6.2 Sol keeps the same base pricing as GPT-6.1 Sol at standard context."""
    # Use 100K tokens (< 272K) so neither triggers a long-context tier.
    sol61 = cost_for_tokens("gpt-6.1-sol", 100_000, 100_000, 0)
    sol62 = cost_for_tokens("gpt-6.2-sol", 100_000, 100_000, 0)
    assert abs(sol61 - sol62) < 0.001, (
        f"GPT-6.2 Sol ({sol62}) and GPT-6.1 Sol ({sol61}) should have the same base rate"
    )
