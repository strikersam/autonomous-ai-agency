"""tasks/directive_dedupe.py — do not queue a CEO directive that is already covered.

The CEO is an LLM and rewords its own directives every cycle: "Fix Telegram
webhook config error in llm-wiki" and "Fix llm-wiki Telegram webhook Render env
error" are one piece of work. Scheduler jobs are deduplicated by exact name and
each job has its own id, so every rewording became a task (2026-12-22: 455 of 699
tasks came from the scheduler, 40 of them about that one webhook).

A directive is skipped while a similar one is open, and for a day after a similar
one ended. Work the owner asked for is tagged ``owner-requested`` and never skipped.
"""
from __future__ import annotations

import re
import time
import unicodedata
from typing import Any

from tasks.models import TaskStatus, _coerce_ts

DIRECTIVE_TAG = "agency"
OWNER_REQUESTED_TAG = "owner-requested"
_SIMILAR = 0.6
_REPEAT_AFTER_SECONDS = 24 * 3600
_PAGE = 200
_MAX_PAGES = 5
_OPEN = (TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.IN_REVIEW,
         TaskStatus.BLOCKED, TaskStatus.NEEDS_CLARIFICATION)
_ENDED = (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.WONT_DO)
_FILE_RE = re.compile(r"[\w-]+\.(?:py|jsx?|tsx?|md|ya?ml|json|toml|txt|sh|css|html)\b")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)*(?:-?rc\d+)?")
# Words that vary between rewordings without changing the work.
_FILLER = frozenset(
    "a an the to for in of and with on from by at is fix resolve address clean up".split()
)


def _parts(title: str) -> tuple[set[str], set[str], set[str]]:
    """``(files, numbers, words)`` named by a directive title."""
    text = unicodedata.normalize("NFKC", title or "").lower()
    text = re.sub(r"[\u2010-\u2015]", "-", text).strip().removeprefix("agency:")
    files = set(_FILE_RE.findall(text))
    text = _FILE_RE.sub(" ", text)
    numbers = set(_NUMBER_RE.findall(text))
    words = re.findall(r"[^\W\d_]+", _NUMBER_RE.sub(" ", text))
    return files, numbers, {w.rstrip("s") or w for w in words if w not in _FILLER}


def same_work(a: str, b: str) -> bool:
    """Whether two directive titles describe the same work.

    Titles naming different files, versions or issue numbers never match.
    """
    files_a, numbers_a, words_a = _parts(a)
    files_b, numbers_b, words_b = _parts(b)
    if (files_a and files_b and files_a != files_b) or (
            numbers_a and numbers_b and numbers_a != numbers_b):
        return False
    left, right = words_a | files_a, words_b | files_b
    if not left or not right:
        return False
    return len(left & right) / len(left | right) >= _SIMILAR


def _company(tags: list[str] | None) -> set[str]:
    return {t for t in tags or [] if t.startswith("company:")}


async def _directives(store: Any, status: TaskStatus, since: float) -> list[Any]:
    """CEO directive tasks in *status* touched after *since* (0 for any age)."""
    found: list[Any] = []
    for page in range(_MAX_PAGES):
        batch = await store.list_all(status=status, limit=_PAGE, offset=page * _PAGE, include_log=False)
        found.extend(t for t in batch if DIRECTIVE_TAG in (t.tags or [])
                     and (_coerce_ts(t.updated_at) or 0) >= since)
        # Newest-created first: a day of slack covers tasks that ran for a while.
        oldest = (_coerce_ts(batch[-1].created_at) or 0) if batch else 0
        if len(batch) < _PAGE or oldest < since - _REPEAT_AFTER_SECONDS:
            break
    return found


async def duplicate_reason(store: Any, title: str, tags: list[str]) -> str | None:
    """Why this CEO directive should not become a task, or ``None`` to proceed."""
    if DIRECTIVE_TAG not in tags or OWNER_REQUESTED_TAG in tags:
        return None
    ended_since = time.time() - _REPEAT_AFTER_SECONDS
    for statuses, since, state in ((_OPEN, 0.0, "is open"), (_ENDED, ended_since, "ended today")):
        for status in statuses:
            for task in await _directives(store, status, since):
                if _company(task.tags) == _company(tags) and same_work(task.title, title):
                    return f"similar task {task.task_id} {state} ({status.value})"
    return None
