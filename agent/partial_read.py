"""agent/partial_read.py — tell the agent when ``read_file`` shows only part of a file.

``WorkspaceTools.read_file`` returns the first characters without saying that there are
more. The tool dispatcher in ``agent/loop.py`` puts a notice before such a result. It
comes first because the context manager shortens long results at the end.

Only the agent's own tool call gets the notice; code that reads files calls
``WorkspaceTools`` directly. A file that is about to be written is checked with
:func:`has_notice`, in case a model copied the line.
"""
from __future__ import annotations

import re
from typing import Any

DEFAULT_LIMIT = 12_000

_NOTICE = re.compile(r"\[partial read: \d+ of \d+ characters shown,")


def _positive(value: Any, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if number > 0 else default


def read_limit(value: Any) -> int:
    """``read_file``'s ``max_chars``: the 12,000 default unless a sane positive integer is given."""
    return _positive(value, DEFAULT_LIMIT)


def read_offset(value: Any) -> int:
    """``read_file``'s ``offset``: 0 unless a positive integer is given."""
    return _positive(value, 0)


def _notice(start: int, end: int, total: int) -> str:
    rest = f'For the rest, call read_file with "offset": {end}.' if end < total else "This is the end of the file."
    return (f"[partial read: {end - start} of {total} characters shown, {start} to {end}. {rest} "
            "This line is not part of the file.]\n")


def read_window(text: str, offset: int = 0, limit: int = DEFAULT_LIMIT) -> str:
    """The part of *text* to show: unchanged when all of it fits, else with a notice before it.

    The default limit is also what one observation may hold, so there the notice is counted
    in; otherwise its last characters would be cut while the notice says they were shown.
    """
    total = len(text)
    if not offset and total <= limit:
        return text
    start = min(offset, total)
    room = limit - len(_notice(start, start + limit, total + limit)) if limit == DEFAULT_LIMIT else limit
    end = min(start + room, total)
    return _notice(start, end, total) + text[start:end]


def has_notice(content: str) -> bool:
    """Whether *content* holds a notice, so it was copied from a partial read."""
    return _NOTICE.search(content) is not None
