"""The digest must be text that Telegram's legacy Markdown mode accepts.

Telegram's rules: entities cannot be nested, and a backslash escapes only outside an entity.
A message with an entity left open is refused with HTTP 400.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from services.daily_digest import DigestSummary, _short_digest, format_digest_markdown

_NOW = datetime(2026, 12, 24, 16, 0, tzinfo=timezone.utc)
_COMMANDS = ["/approve dec_xxxx", "/redirect dec_xxxx <text>"]


def _entities(text: str) -> list[tuple[str, str]]:
    """The (marker, content) spans Telegram would read; fails on one left open."""
    found: list[tuple[str, str]] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char == "\\" and text[i + 1:i + 2] in ("_", "*", "`", "["):
            i += 2
        elif char in "_*`":
            end = text.find(char, i + 1)
            assert end != -1, f"entity {char!r} left open at: {text[i:i + 60]!r}"
            found.append((char, text[i + 1:end]))
            i = end + 1
        else:
            i += 1
    return found


def _summary() -> DigestSummary:
    run = {"run_id": "wfo_a1", "goal": "fix *this* `_thing_` [now]"}
    decision = {
        "decision_id": "dec_b2",
        "decision_type": "scope_change",
        "context": {"one_liner": "use snake_case?"},
    }
    return DigestSummary(
        awaiting_review=[run], pending_decisions=[decision], recent_wins=[run],
        counts={"awaiting_review": 1, "pending_decisions": 1, "recent_wins_24h": 1},
    )


def _code(text: str) -> list[str]:
    return [content for marker, content in _entities(text) if marker == "`"]


def test_full_digest_is_accepted() -> None:
    text = format_digest_markdown(_summary(), generated_utc=_NOW.isoformat())
    assert _code(text)[-2:] == _COMMANDS


def test_empty_digest_is_accepted() -> None:
    text = format_digest_markdown(DigestSummary(), generated_utc=_NOW.isoformat())
    assert _code(text) == _COMMANDS


@pytest.mark.parametrize("path", [None, "/data/my_workspace/pastes/digest-2026-12-24.md"])
def test_short_digest_is_accepted(path: str | None) -> None:
    text = _short_digest(_summary(), _NOW, path)
    assert _code(text) == ([path] if path else []) + _COMMANDS
