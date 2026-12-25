"""Tell a new attempt that what an earlier one reported is not in the project.

A task that is tried again gets the earlier reports as conversation. They read "Applied steps: 6/7"
and name errors in code of that attempt, but its edits were thrown away with its workspace. The next
attempt then planned to repair errors the project never had, and failed on that.
"""
from __future__ import annotations

from typing import Any

_NOTE = (
    "[Report of an earlier attempt at this task. That attempt worked in its own copy: its edits are not "
    "in the project unless the files show them. Errors named below may be in that lost code. Read the "
    "current files before planning a fix for any of them, and plan the whole task again.]\n"
)


def _is_report(turn: dict[str, Any]) -> bool:
    """A run's own report (``AgentRunner._build_report``) that names no pull request."""
    text = str(turn.get("content") or "")
    return (turn.get("role") == "assistant" and "## Goal: " in text
            and "\n**Applied steps:** " in text and "\n**PR:** " not in text)


def mark(conversation: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The *conversation* with that note in front of each earlier report; the stored one is unchanged."""
    return [{**turn, "content": _NOTE + turn["content"]} if _is_report(turn) else turn for turn in conversation]
