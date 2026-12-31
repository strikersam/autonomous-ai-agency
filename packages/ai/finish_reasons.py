"""packages/ai/finish_reasons.py — one table from native stop reasons to OpenAI's.

Every provider names the end of a reply differently. This module is the only place
that says what each name means, so the ``/v1`` router, the ``packages/llm`` router and
the agent loop's guard cannot disagree. It has no imports from the rest of the repo.
"""
from __future__ import annotations

from typing import Any

# The reply was cut off at an output limit: Anthropic/Bedrock ``max_tokens``,
# Ollama ``length``, Gemini ``MAX_TOKENS``.
TRUNCATED_REASONS = frozenset({"length", "max_tokens", "max_output_tokens"})

# The provider withheld the reply or the rest of it: OpenAI ``content_filter``,
# Anthropic ``refusal``, Bedrock ``guardrail_intervened`` / ``content_filtered``,
# and the blocking values of Gemini's ``finishReason``.
FILTERED_REASONS = frozenset({
    "content_filter", "content_filtered", "refusal", "guardrail_intervened",
    "safety", "recitation", "blocklist", "prohibited_content", "spii", "image_safety",
})

_TOOL_REASONS = frozenset({"tool_calls", "tool_use", "function_call"})


def _normalised(native: Any) -> str:
    return native.strip().lower() if isinstance(native, str) else ""


def is_truncated_reason(native: Any) -> bool:
    """True when *native* says the reply stopped at the output limit."""
    return _normalised(native) in TRUNCATED_REASONS


def is_filtered_reason(native: Any) -> bool:
    """True when *native* says a content filter or a refusal stopped the reply."""
    return _normalised(native) in FILTERED_REASONS


def openai_finish_reason(native: Any, *, has_tool_calls: bool = False) -> str:
    """``stop``, ``length``, ``tool_calls`` or ``content_filter`` for a finished reply.

    Truncation and filtering win over *has_tool_calls*: the arguments of a tool call
    that was cut off are incomplete, and the caller has to be told.
    """
    if is_truncated_reason(native):
        return "length"
    if is_filtered_reason(native):
        return "content_filter"
    if has_tool_calls or _normalised(native) in _TOOL_REASONS:
        return "tool_calls"
    return "stop"
