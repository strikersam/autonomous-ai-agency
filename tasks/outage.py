"""tasks/outage.py — a task waits out a brain outage instead of being used up by it.

Every "no provider answered" used to spend one of a task's five dispatch attempts,
then its five automatic retries, after which self-heal retired it to FAILED for
good. One evening with the home PC off and the free tiers rate-limited ended every
task on the board that way. An outage says nothing about the task, so it now stays
queued with a growing pause and runs again when a provider answers. It is parked as
BLOCKED only after ``TASK_OUTAGE_WAIT_HOURS`` without one working run.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from agent.run_resume import is_outage_text
from tasks.models import Task, TaskStatus

log = logging.getLogger("qwen-proxy")

EVENT = "brain_outage"
CONTINUED = "run_continued"
MAX_CONTINUATIONS = 20
_BASE_S = 120.0
_MAX_S = 1800.0
# Events after which an earlier outage or continuation no longer counts.
_RESETS = frozenset({"runtime_retry_reset", "execution_finished"})


class BrainOutage(RuntimeError):
    """No brain provider answered; says nothing about the task itself."""


def is_outage(exc: BaseException) -> bool:
    """True when *exc* means the whole provider chain was down or rate-limited."""
    return isinstance(exc, BrainOutage) or is_outage_text(exc)


def _entries(task: Task, event_type: str, resets: frozenset[str]) -> list[Any]:
    found: list[Any] = []
    for entry in task.execution_log:
        if entry.event_type in resets:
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


def continue_later(task: Task, done: int, total: int) -> bool:
    """Queue a run that ran out of time to go on from its saved steps; False at the cap."""
    if len(_entries(task, CONTINUED, _RESETS)) >= MAX_CONTINUATIONS:
        return False
    _requeue(task, 0)
    task.add_log(
        f"Time for this run is up with {done} of {total} step(s) done; the next run continues from there",
        event_type=CONTINUED, actor="system:coordinator", task_status=task.status,
    )
    return True
