"""tasks/directive_dedupe.py — do not queue a CEO directive that is already covered.

The CEO is an LLM and rewords its own directives every cycle: "Fix Telegram
webhook config error in llm-wiki" and "Fix llm-wiki Telegram webhook Render env
error" are one piece of work. Scheduler jobs are deduplicated by exact name and
each job has its own id, so every rewording became a task (2026-12-22: 455 of 699
tasks came from the scheduler, 40 of them about that one webhook).

A directive the LLM wrote (tag ``ceo-directive``) is skipped while a similar one is
open, and for a day after a similar one ended. The platform's own periodic
directives and the owner's requests carry no such tag, so they are never skipped.
Matching leans towards "different": a missed copy costs one task, a wrong match
drops real work.
"""
from __future__ import annotations

import re
import time
import unicodedata
from typing import Any

from tasks.models import TaskStatus, _coerce_ts

DIRECTIVE_TAG = "agency"
LLM_DIRECTIVE_TAG = "ceo-directive"
_SIMILAR = 0.6
_REPEAT_AFTER_SECONDS = 24 * 3600
_ISSUE_AGAIN_AFTER_SECONDS = 7 * _REPEAT_AFTER_SECONDS
_PAGE = 200
_MAX_PAGES = 5
_OPEN = (TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.IN_REVIEW,
         TaskStatus.BLOCKED, TaskStatus.NEEDS_CLARIFICATION)
_ENDED = (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.WONT_DO)
_FILE_RE = re.compile(r"[\w-]+\.[a-z][a-z0-9]{0,4}\b")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)*(?:-?rc\d+)?")
# Words that vary between rewordings without changing the work.
_FILLER = frozenset(
    "a an the to for in of and with on from by at is fix resolve address clean up".split()
)
# Leading verbs by what they do. Two known kinds that differ are different work;
# "remove the marker" and "resolve the marker" are the same, hence one kind.
_VERB_KINDS = {verb: kind for kind, verbs in {
    "repair": "fix resolve address repair clean correct remove delete drop suppress stop",
    "disable": "disable", "build": "add enable create implement introduce increase raise extend",
    "inspect": "evaluate review investigate diagnose audit assess research analyze",
    "test": "test", "document": "document",
    "lower": "decrease reduce lower shorten",
}.items() for verb in verbs.split()}
_PREFIX_RE = re.compile(r"([a-z][a-z -]*):\s")
_TARGET_RE = re.compile(r"\b(?:for|in|on|to|at|from)\b(?!.*\b(?:for|in|on|to|at|from)\b)(.*)")

# "Evaluate <product> v1.2 release notes for platform upgrade", after the prefix.
# Only these general words may follow the version: a specific purpose ("for
# sandbox isolation") or a second job ("and upgrade") is work of its own.
_RELEASE_CHECK_RE = re.compile(
    r"(?:evaluate|review) (\D+?) v?\d+(?:\.\d+)+(?:-?rc\d+)?"
    r"(?: (?:release|notes|for|our|the|platform|compatibility|upgrade|adoption|local-llm-server))*")


def _normalize(title: str) -> str:
    text = unicodedata.normalize("NFKC", title or "").lower()
    return re.sub(r"[\u2010-\u2015]", "-", text).strip().removeprefix("agency:").strip()


def _words(text: str) -> set[str]:
    plain = _NUMBER_RE.sub(" ", _FILE_RE.sub(" ", text))
    found = re.findall(r"[^\W\d_]+(?:\+\+|#)?", plain)
    return {w.rstrip("s") or w for w in found if w not in _FILLER}


def _action(text: str) -> tuple[str, str]:
    """``(prefix, kind of verb)`` a title starts with; empty when unknown."""
    prefix = _PREFIX_RE.match(text)
    if prefix:
        text = text[prefix.end():]
    verb = re.match(r"[a-z]+", text)
    return prefix.group(1) if prefix else "", _VERB_KINDS.get(verb.group(), "") if verb else ""


def _target(text: str) -> set[str]:
    """Words after the last preposition: what the work is about or where it is."""
    found = _TARGET_RE.search(text)
    return _words(found.group(1)) if found else set()


def _release_checked(text: str) -> set[str]:
    """The product whose release a title asks to evaluate; empty for other work."""
    prefix = _PREFIX_RE.match(text)
    found = _RELEASE_CHECK_RE.fullmatch(text[prefix.end():] if prefix else text)
    if not found or _TARGET_RE.search(found.group(1)):
        return set()
    return set(found.group(1).split())  # not _words(): it drops "node.js" as a file name


def _conflict(a: set[str], b: set[str]) -> bool:
    return bool(a and b and a != b)


def same_work(a: str, b: str) -> bool:
    """Whether two directive titles describe the same work.

    Titles that name different files, versions or issue numbers, start with a
    different kind of action, or end in different targets never match.
    """
    a, b = _normalize(a), _normalize(b)
    files_a, files_b = set(_FILE_RE.findall(a)), set(_FILE_RE.findall(b))
    numbers_a, numbers_b = (set(_NUMBER_RE.findall(_FILE_RE.sub(" ", t))) for t in (a, b))
    (prefix_a, verb_a), (prefix_b, verb_b) = _action(a), _action(b)
    if (_conflict(files_a, files_b) or _conflict(numbers_a, numbers_b)
            or prefix_a != prefix_b or (verb_a and verb_b and verb_a != verb_b)):
        return False
    left, right = _words(a) | files_a, _words(b) | files_b
    if not left or not right:
        return False
    product_a, product_b = _release_checked(a), _release_checked(b)
    if numbers_a == numbers_b and (product_a or product_b):  # only a like evaluation repeats one
        return product_a == product_b
    target_a, target_b = _target(a), _target(b)
    if target_a and target_b and target_a - right and target_b - left:
        return False
    return len(left & right) / len(left | right) >= _SIMILAR


def repeats_llm_directive(directive: Any, accepted: list[Any]) -> bool:
    """Whether an LLM-written directive rewords one already accepted this cycle."""
    return LLM_DIRECTIVE_TAG in (directive.tags or []) and any(
        _company(directive.tags) == _company(other.tags) and same_work(directive.title, other.title)
        for other in accepted)


def _company(tags: list[str] | None) -> set[str]:
    return {t for t in tags or [] if t.startswith("company:")}


async def handled_issue_units(store: Any) -> set[str]:
    """Tags of the issue pieces with a task that is open or ended within the last week."""
    from tasks.issue_units import ISSUE_TAG

    ended_since = time.time() - _ISSUE_AGAIN_AFTER_SECONDS
    found: set[str] = set()
    for statuses, since in ((_OPEN, 0.0), (_ENDED, ended_since)):
        for status in statuses:
            for task in await _directives(store, status, since):
                found.update(t for t in task.tags or [] if t.startswith(ISSUE_TAG))
    return found


async def issue_unit_reason(store: Any, tags: list[str]) -> str | None:
    """Why the piece of a GitHub issue named in *tags* needs no new task, or ``None``."""
    from tasks.issue_units import ISSUE_TAG

    wanted = {t for t in tags if t.startswith(ISSUE_TAG)}
    if wanted and wanted & await handled_issue_units(store):
        return f"{', '.join(sorted(wanted))} has a task that is open or ended this week"
    return None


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
    if LLM_DIRECTIVE_TAG not in tags:
        return None
    ended_since = time.time() - _REPEAT_AFTER_SECONDS
    for statuses, since, state in ((_OPEN, 0.0, "is open"), (_ENDED, ended_since, "ended today")):
        for status in statuses:
            for task in await _directives(store, status, since):
                if _company(task.tags) == _company(tags) and same_work(task.title, title):
                    return f"similar task {task.task_id} {state} ({status.value})"
    return None
