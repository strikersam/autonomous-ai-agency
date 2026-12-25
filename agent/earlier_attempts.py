"""Tell a new attempt that what an earlier one reported is not in the project.

A task that is tried again gets the earlier reports in its conversation and once more in its text.
They read "Applied steps: 6/7" and name errors in code of that attempt, but its edits were thrown away
with its workspace. The next attempt then planned to repair errors the project never had.
"""
from __future__ import annotations

import re
from typing import Any

_NOTE = (
    "[Report of an earlier attempt, which worked in its own copy: its edits are not in the project unless "
    "the files show them. An error named here may be in that lost code: read the current files before "
    "planning a fix for it.]\n"
)


def _is_report(turn: dict[str, Any]) -> bool:
    """A run's own report (``AgentRunner._build_report``) that names no pull request."""
    text = str(turn.get("content") or "")
    return (turn.get("role") == "assistant" and "## Goal: " in text
            and "\n**Applied steps:** " in text and "\n**PR:** " not in text)


def mark(conversation: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The *conversation* with that note in front of each earlier report; the stored one is unchanged."""
    return [{**turn, "content": _NOTE + turn["content"]} if _is_report(turn) else turn for turn in conversation]


def mark_text(instruction: str, conversation: list[dict[str, Any]]) -> str:
    """The task text with the same note in the comments it repeats from the *conversation*."""
    reports = {turn["content"] for turn in conversation if _is_report(turn)}
    if not reports:
        return instruction
    # Whole comments only: a report may begin like another one. A person who quotes a report is no agent author.
    texts = "|".join(re.escape(text) for text in sorted(reports, key=len, reverse=True))
    return re.sub(rf"^(- (?:agent|runtime):[^\n]*?: )({texts})(?=\n- |\n\n|\Z)", lambda m: m[1] + _NOTE + m[2],
                  instruction, flags=re.MULTILINE)


def without_notes(text: str) -> str:
    """*text* as it was before marking, for a search of the project for its words."""
    return text.replace(_NOTE, "")
