"""tasks/outage.py — a task waits out a brain outage instead of being used up by it.

Every "no provider answered" used to spend one of a task's five dispatch attempts,
then its five automatic retries, after which self-heal retired it to FAILED for
good. One evening with the home PC off and the free tiers rate-limited ended every
task on the board that way. An outage says nothing about the task, so it now stays
queued with a growing pause and runs again when a provider answers. It is parked as
BLOCKED only after ``TASK_OUTAGE_WAIT_HOURS`` without one working run. A lost sandbox
(``services/sandbox_loss.py``) is waited out the same way, with shorter pauses.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from agent.run_resume import OUTAGE, is_outage_step, is_outage_text
from tasks.models import Task, TaskStatus

log = logging.getLogger("qwen-proxy")

EVENT = "brain_outage"
SANDBOX_EVENT = "sandbox_outage"
SANDBOX_BUSY = "sandbox_busy"
CONTINUED = "run_continued"
MAX_CONTINUATIONS = 20
MAX_IDLE = 3  # continuations in a row that finished no further step
_BASE_S = 120.0
_MAX_S = 1800.0
_SANDBOX_BASE_S = 30.0
_BUSY_S = 60.0
# A task ends only after this many losses as well: two drops far apart are no lasting outage.
_MIN_LOSSES = 5
# Events after which an earlier outage or continuation no longer counts.
_RESETS = frozenset({"runtime_retry_reset", "execution_finished"})


class BrainOutage(RuntimeError):
    """No brain provider answered; says nothing about the task itself."""


class SandboxOutage(BrainOutage):
    """No sandbox to work in: it would not open, was lost, or its disk is full."""

    def __init__(self, message: str, steps_done: int = 0) -> None:
        super().__init__(message)
        self.steps_done = steps_done


def is_outage(exc: BaseException) -> bool:
    """True when *exc* means the whole provider chain was down or rate-limited."""
    return isinstance(exc, BrainOutage) or is_outage_text(exc)


def result_is_outage(output: str | None, metadata: dict[str, Any]) -> bool:
    """True when a failed result means no provider answered.

    The agent loop says so itself; its report also quotes test output, so the text is only
    read for agents that return nothing else.
    """
    raw = metadata.get("raw_result")
    if metadata.get("interrupted"):
        return metadata["interrupted"] == OUTAGE
    if isinstance(raw, dict) and raw.get("steps"):
        return any(isinstance(s, dict) and is_outage_step(s) for s in raw["steps"])
    return is_outage_text(output)


def _entries(task: Task, event_type: str, resets: frozenset[str]) -> list[Any]:
    found: list[Any] = []
    for entry in task.execution_log:
        # A run that failed on its own merits still proves that a provider answered.
        worked = event_type == EVENT and (entry.metadata or {}).get("brain_answered")
        if entry.event_type in resets or worked:
            found = []
        elif entry.event_type == event_type:
            found.append(entry)
    return found


def _requeue(task: Task, delay_s: float) -> None:
    task.pending_agent_run = True
    task.retry_not_before = time.time() + delay_s if delay_s else None
    if task.status == TaskStatus.IN_PROGRESS:
        task.status = TaskStatus.TODO


def defer(task: Task, exc: BaseException) -> bool:
    """Queue *task* again after a pause; False once the outage has outlasted the limit."""
    from packages.config import settings
    from tasks.store import _ts_to_float

    if isinstance(exc, SandboxOutage):
        return _defer_for_sandbox(task, exc)
    earlier = _entries(task, EVENT, _RESETS | {CONTINUED})
    if earlier:
        waited = time.time() - (_ts_to_float(earlier[0].timestamp) or time.time())
        if waited > settings.task_outage_wait_hours * 3600:
            return False
    delay = min(_BASE_S * 2 ** min(len(earlier), 10), _MAX_S)
    _requeue(task, delay)
    task.add_log(
        f"No brain provider answered; waiting {delay / 60:.0f} min, then continuing "
        f"(this does not use up a retry): {str(exc)[:300]}",
        level="warning", event_type=EVENT, actor="system:coordinator", task_status=task.status,
    )
    log.warning("Task %s waits %.0fs for a brain provider: %s", task.task_id, delay, str(exc)[:200])
    return True


def _defer_for_sandbox(task: Task, exc: SandboxOutage) -> bool:
    """Like :func:`defer`; a run that got further starts the wait anew, and a full house never ends it."""
    from packages.config import settings
    from services.sandbox_loss import BUSY
    from tasks.store import _ts_to_float

    if busy := BUSY in str(exc):
        event, delay, why = SANDBOX_BUSY, _BUSY_S, "All sandboxes are busy"
    else:
        earlier, best = [], 0
        # A run that got as far as asking a brain had a sandbox.
        for entry in _entries(task, SANDBOX_EVENT, _RESETS | {CONTINUED, EVENT}):
            done = int((entry.metadata or {}).get("done", 0))
            earlier, best = ([entry], done) if done > best else ([*earlier, entry], best)
        if exc.steps_done > best:
            earlier = []
        if len(earlier) >= _MIN_LOSSES:
            waited = time.time() - (_ts_to_float(earlier[0].timestamp) or time.time())
            if waited > settings.task_outage_wait_hours * 3600:
                return False
        event, why = SANDBOX_EVENT, "The sandbox is not available"
        delay = min(_SANDBOX_BASE_S * 2 ** min(len(earlier), 10), _MAX_S)
    _requeue(task, delay)
    task.add_log(
        f"{why}; trying again in {delay:.0f} s and going on from the last finished step "
        f"(this does not use up a retry): {str(exc)[:300]}",
        level="info" if busy else "warning", event_type=event, actor="system:coordinator",
        task_status=task.status, metadata={"done": exc.steps_done},
    )
    log.warning("Task %s waits %.0fs for a sandbox: %s", task.task_id, delay, str(exc)[:200])
    return True


def is_continuation(doc: dict[str, Any]) -> bool:
    """True for a stored task whose last run ended with saved steps left to continue."""
    for entry in reversed(doc.get("execution_log") or []):
        if entry.get("event_type") == CONTINUED or (
                entry.get("event_type") == SANDBOX_EVENT and (entry.get("metadata") or {}).get("done")):
            return True
        if entry.get("event_type") in ("execution_context", "runtime_retry_reset"):
            return False  # a newer run started; a deferral before it starts logs neither
    return False


def continue_later(task: Task, done: int, total: int) -> bool:
    """Queue a run that ran out of time to go on from its saved steps; False at the cap."""
    earlier = _entries(task, CONTINUED, _RESETS)
    if len(earlier) >= MAX_CONTINUATIONS:
        return False
    counts = [int((entry.metadata or {}).get("done", 0)) for entry in earlier] + [done]
    idle = 0
    for before, now in zip(counts, counts[1:]):
        idle = idle + 1 if now <= before else 0
    if idle >= MAX_IDLE:
        return False  # its steps cannot be saved or need more than one run: this would repeat for ever
    _requeue(task, 0)
    task.add_log(
        f"Time for this run is up with {done} of {total} step(s) done; the next run continues from there",
        event_type=CONTINUED, actor="system:coordinator", task_status=task.status, metadata={"done": done},
    )
    return True
