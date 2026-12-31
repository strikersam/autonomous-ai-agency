"""Detect a model response that the provider cut off or withheld.

A reply that stopped at ``max_tokens``, or that a content filter or refusal stopped, is a
partial answer; treating it as complete yields half a JSON plan or a half-written file.
The guard is a pure function over the provider's ``finish_reason`` so callers can fail
loudly instead of parsing it. The reasons themselves live in ``packages/ai/finish_reasons.py``.
"""

from __future__ import annotations

from typing import Any

from packages.ai.finish_reasons import is_filtered_reason, is_truncated_reason


class TruncatedResponseError(RuntimeError):
    """Raised when a response ended because it hit the output-token limit."""


class FilteredResponseError(TruncatedResponseError):
    """Raised when a content filter or a refusal stopped the response.

    A subclass, so every caller that lets a cut-off reply fail the step does the same
    here. ``is_truncated`` stays False for it: a larger token budget would not help.
    """


def is_truncated(finish_reason: Any) -> bool:
    """True when ``finish_reason`` says the provider stopped at its output limit."""
    return is_truncated_reason(finish_reason)


def require_complete(finish_reason: Any) -> None:
    """Raise if the response was cut off at the limit or stopped by a filter or refusal."""
    if is_truncated(finish_reason):
        raise TruncatedResponseError(
            f"response truncated by provider (finish_reason={finish_reason!r})"
        )
    if is_filtered_reason(finish_reason):
        raise FilteredResponseError(
            f"response stopped by a content filter or refusal (finish_reason={finish_reason!r})"
        )
