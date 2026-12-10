"""Anthropic cache reads must be costed, not clamped away.

Anthropic's ``usage.input_tokens`` excludes cache reads and writes. Passed
straight through as ``prompt_tokens``, ``cost_for_tokens`` clamped
``cached_tokens`` to that uncached remainder, so a call with 1M cache-read
tokens and 50 uncached tokens was costed at about $0.0002 instead of $0.20.
"""
from __future__ import annotations

import json

import httpx
import pytest

from packages.ai.cost_tracker import anthropic_prompt_tokens, cost_for_tokens
from packages.ai.router import ProviderRouter
from packages.llm.config import ProviderConfig
from packages.llm.providers.anthropic import AnthropicProvider

RAW_USAGE = {
    "input_tokens": 50,
    "output_tokens": 0,
    "cache_read_input_tokens": 1_000_000,
    "cache_creation_input_tokens": 0,
}
# Opus 5.5: $4/MTok input, cache reads at 0.05x -> $0.20 per 1M cached,
# plus 50 uncached tokens at $4/MTok.
EXPECTED_COST = 0.20 + 50 * 4.0 / 1_000_000


def test_prompt_count_includes_cache_reads_and_writes() -> None:
    usage = dict(RAW_USAGE, cache_creation_input_tokens=7)
    assert anthropic_prompt_tokens(usage) == 50 + 1_000_000 + 7


def test_provider_usage_keeps_cache_reads_inside_the_prompt_count() -> None:
    provider = AnthropicProvider(ProviderConfig(
        id="anthropic-test", kind="anthropic",
        base_url="https://api.anthropic.com", key_env=["ANTHROPIC_API_KEY"],
    ))
    data = {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
            "usage": RAW_USAGE}
    usage = provider._parse(data, model="claude-opus-5-5", latency_ms=0).usage
    assert usage.prompt_tokens == 1_000_050
    assert usage.cached_tokens == 1_000_000
    cost = cost_for_tokens("claude-opus-5-5", usage.prompt_tokens, 0, usage.cached_tokens)
    assert cost == pytest.approx(EXPECTED_COST)


def test_router_translated_usage_costs_cache_reads() -> None:
    body = {"id": "msg_1", "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn", "usage": RAW_USAGE}
    resp = httpx.Response(200, content=json.dumps(body).encode(),
                          headers={"content-type": "application/json"})
    usage = ProviderRouter._anthropic_to_openai_response(resp, "claude-opus-5-5").json()["usage"]
    # The client-facing figure is unchanged ...
    assert usage["prompt_tokens"] == 50
    # ... while the count used for cost includes the cache reads.
    prompt = anthropic_prompt_tokens(usage)
    cost = cost_for_tokens("claude-opus-5-5", prompt, 0, usage["cache_read_input_tokens"])
    assert cost == pytest.approx(EXPECTED_COST)


def test_provider_cost_discounts_cache_reads() -> None:
    """LLMProvider.cost billed every prompt token at the full input rate, so
    once cache reads sit inside prompt_tokens a 1M-token Opus 5.5 cache read
    was estimated at $4 instead of $0.20 (Codex, #1877)."""
    from packages.llm.registry import get_registry
    from packages.llm.types import Usage

    spec = get_registry().get("claude-opus-5-5")
    assert spec is not None
    provider = AnthropicProvider(ProviderConfig(
        id="anthropic-test", kind="anthropic",
        base_url="https://api.anthropic.com", key_env=["ANTHROPIC_API_KEY"],
    ))
    usage = Usage(prompt_tokens=1_000_050, completion_tokens=0, cached_tokens=1_000_000)
    rate = spec.input_cost_per_1m / 1_000_000
    expected = 50 * rate + 1_000_000 * rate * 0.05
    assert provider.cost("claude-opus-5-5", usage) == pytest.approx(expected)


# ── Cache writes: Anthropic bills 1.25x the input rate (5-minute TTL), 2x (1-hour) ──
_M = 1_000_000
_OPUS_IN = 4.0  # Opus 5.5: $4 per MTok input


def _write_usage(total: int, split=None) -> dict:
    usage = {"input_tokens": 0, "output_tokens": 0,
             "cache_read_input_tokens": 0, "cache_creation_input_tokens": total}
    if split is not None:
        usage["cache_creation"] = split
    return usage


def _cost(usage: dict) -> float:
    from packages.ai.cost_tracker import cache_write_surcharge_tokens
    return cost_for_tokens("claude-opus-5-5", anthropic_prompt_tokens(usage), 0, 0,
                           cache_write_extra=cache_write_surcharge_tokens(usage))


@pytest.mark.parametrize("split, expected", [
    ({"ephemeral_5m_input_tokens": _M, "ephemeral_1h_input_tokens": 0}, 1.25 * _OPUS_IN),
    ({"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": _M}, 2.0 * _OPUS_IN),
    ({"ephemeral_5m_input_tokens": _M // 2, "ephemeral_1h_input_tokens": _M // 2},
     0.5 * 1.25 * _OPUS_IN + 0.5 * 2.0 * _OPUS_IN),
    (None, 1.25 * _OPUS_IN),  # no split: the whole write count is priced as 5-minute
])
def test_cache_writes_cost_their_ttl_rate(split, expected) -> None:
    assert _cost(_write_usage(_M, split)) == pytest.approx(expected)


@pytest.mark.parametrize("split", ["garbage", {"ephemeral_1h_input_tokens": "inf"}, [1, 2]])
def test_a_malformed_split_never_raises_and_falls_back_to_5m(split) -> None:
    assert _cost(_write_usage(_M, split)) == pytest.approx(1.25 * _OPUS_IN)


def test_write_pricing_leaves_token_counts_unchanged() -> None:
    usage = _write_usage(_M, {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": _M})
    assert anthropic_prompt_tokens(usage) == _M  # only cost moves, not counted tokens


def test_openai_shaped_usage_has_no_write_surcharge() -> None:
    from packages.ai.cost_tracker import cache_write_surcharge_tokens
    usage = {"prompt_tokens": 100, "completion_tokens": 5,
             "prompt_tokens_details": {"cached_tokens": 40}}
    assert cache_write_surcharge_tokens(usage) == 0.0


def test_router_translation_keeps_the_ttl_split() -> None:
    split = {"ephemeral_5m_input_tokens": 3, "ephemeral_1h_input_tokens": 7}
    body = {"id": "msg_2", "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn", "usage": _write_usage(10, split)}
    resp = httpx.Response(200, content=json.dumps(body).encode(),
                          headers={"content-type": "application/json"})
    usage = ProviderRouter._anthropic_to_openai_response(resp, "claude-opus-5-5").json()["usage"]
    assert usage["cache_creation"] == split


def test_recorded_spend_includes_the_write_surcharge(monkeypatch) -> None:
    from packages.ai import cost_tracker as ct
    monkeypatch.setattr(ct, "_total_cost_usd", 0.0)
    before = ct._total_cost_usd
    ct.record_usage("claude-opus-5-5", provider_id="anthropic", prompt_tokens=_M,
                    cache_write_extra=_M * 1.0)  # 1M one-hour writes: 1.0x on top of input
    assert ct._total_cost_usd - before == pytest.approx(2.0 * _OPUS_IN)
