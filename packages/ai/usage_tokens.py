"""Provider usage-block token counts, read defensively for cost accounting.

Split out of ``packages/ai/cost_tracker.py`` (which re-exports these names) to keep
that module under the 800-line limit (CLAUDE.md rule 28).
"""
from __future__ import annotations


def _usage_int(value) -> int:
    """Read a provider usage count as a non-negative int, never raising.

    A provider that sends a non-numeric count must not break cost accounting: the
    router's cost hook calls this inside a block whose ``except Exception`` would
    skip the response's cost, user-token and agent-spend recording, leaving later
    budget checks with understated totals. An unreadable count reads as 0, which
    estimates the tokens at the full input rate instead of dropping the charge.
    """
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):  # OverflowError: float("inf")
        return 0


def cached_prompt_tokens(usage: dict) -> int:
    """Prompt tokens served from cache, whichever usage shape the provider sent.

    Anthropic reports ``cache_read_input_tokens``; OpenAI-shaped APIs (OpenAI,
    Mistral and the other OpenAI-compatible providers) report
    ``prompt_tokens_details.cached_tokens``, and the Responses API
    ``input_tokens_details.cached_tokens``. Reading only the Anthropic field left
    every other provider's cache-read discount unused.
    """
    anthropic = _usage_int(usage.get("cache_read_input_tokens"))
    if anthropic:
        return anthropic
    for key in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(key)
        if isinstance(details, dict):
            nested = _usage_int(details.get("cached_tokens"))
            if nested:
                return nested
    return 0


def anthropic_prompt_tokens(usage: dict) -> int:
    """Total prompt tokens for an Anthropic ``usage`` block.

    Anthropic's ``input_tokens`` excludes cache reads and cache writes, which it
    reports separately. Everything else here (``cost_for_tokens``, OpenAI- and
    Gemini-shaped usage) treats cached tokens as a subset of the prompt count,
    so an Anthropic count passed through unchanged clamps cache reads to the
    uncached remainder and prices a cache-heavy call as nearly free. Cache
    writes are counted at the plain input rate (Anthropic bills them at 1.25x
    or 2x); ``cache_write_surcharge_tokens`` prices the difference.
    """
    return (
        _usage_int(usage.get("input_tokens", usage.get("prompt_tokens")))
        + _usage_int(usage.get("cache_read_input_tokens"))
        + _usage_int(usage.get("cache_creation_input_tokens"))
    )


# Anthropic bills cache writes at these multiples of the input rate.
_WRITE_TTL_MULTIPLIERS = (("ephemeral_5m_input_tokens", 1.25), ("ephemeral_1h_input_tokens", 2.0))


def cache_write_surcharge_tokens(usage: dict) -> float:
    """Input-rate token equivalents Anthropic bills for cache writes beyond the plain rate.

    ``anthropic_prompt_tokens`` already counts every write once at the input rate, so
    a 5-minute write adds 0.25 and a 1-hour write 1.0. The TTL split comes from
    ``usage["cache_creation"]``; writes it does not account for (or a missing or
    malformed split) are priced as 5-minute writes, the API default. Never raises.
    """
    total = _usage_int(usage.get("cache_creation_input_tokens"))
    split = usage.get("cache_creation")
    split = split if isinstance(split, dict) else {}
    counts = [_usage_int(split.get(key)) for key, _ in _WRITE_TTL_MULTIPLIERS]
    counts[0] += max(0, total - sum(counts))
    return sum(n * (mult - 1.0) for n, (_, mult) in zip(counts, _WRITE_TTL_MULTIPLIERS))


def usage_counts(usage: dict, *, anthropic: bool = False) -> tuple[int, int, int, int]:
    """``(prompt, completion, cached, total)`` from a provider usage block.

    Every count goes through ``_usage_int``, so no malformed value can raise in
    the router's cost hook and make it skip cost, user-token and agent-spend
    recording. ``total`` falls back to prompt + completion when the provider
    sends none.
    """
    prompt = _usage_int(usage.get("prompt_tokens"))
    completion = _usage_int(usage.get("completion_tokens"))
    total = _usage_int(usage.get("total_tokens")) or (prompt + completion)
    if anthropic:
        prompt = anthropic_prompt_tokens(usage)
    return prompt, completion, cached_prompt_tokens(usage), total
