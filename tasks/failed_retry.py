"""tasks/failed_retry.py — a failed task gets another try without anybody pressing Retry.

Only blocked, stranded and portfolio tasks were tried again; every other failure stayed on
the board until a person clicked "Retry" (operator, 2026-12-31). A pass of the review
autopilot (``tasks/review_autopilot.py``), so its control switches this off too.

A task is retried up to three times, after 1, 2 and 4 hours. Left alone are: portfolio
ideas (``portfolio_intake.retry_failed`` has them), work that only a person may approve, a
task a person moved to Failed, one that ``services/self_heal.py`` retired, and one that a
newer task with the same title replaces.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from tasks.models import Task, TaskStatus
from tasks.service import TaskWorkflowService, only_a_person_may_approve
from tasks.store import TaskStore, _ts_to_float
from tasks.verification import is_human_actor

log = logging.getLogger("qwen-proxy")

RETRIED = "failed_task_retried"
MAX_RETRIES = 3
_FIRST_WAIT_S = 3600.0
_PER_PASS = 3
_SCAN = 200


def _by_a_person(actor: str | None) -> bool:
    from tasks.review_autopilot import _AGENT_ID

    return is_human_actor(actor) and not _AGENT_ID.fullmatch(actor or "")


def _retries(task: Task) -> int:
    """Automatic retries since a person last acted on the task."""
    n = 0
    for entry in reversed(task.execution_log):
        if _by_a_person(entry.actor):
            break
        n += entry.event_type == RETRIED
    return n


def _failed_by_a_person(task: Task) -> bool:
    moved = next((e for e in reversed(task.execution_log) if e.event_type == "status_changed"), None)
    return moved is not None and _by_a_person(moved.actor)


def due(task: Task, now: float) -> bool:
    """Whether *task* failed, may be tried again, and has waited long enough."""
    from packages.config.runs_settings import task_auto_retry_cap

    if (task.status is not TaskStatus.FAILED or not task.agent_id or task.source == "portfolio"
            or task.auto_retry_count >= task_auto_retry_cap()):
        return False
    tried = _retries(task)
    if tried >= MAX_RETRIES or now - _ts_to_float(task.updated_at) < _FIRST_WAIT_S * 2 ** tried:
        return False
    return not _failed_by_a_person(task) and not only_a_person_may_approve(task)


async def _newest_by_title(store: TaskStore) -> dict[str, float]:
    newest: dict[str, float] = {}
    for task in await store.list_all(limit=_SCAN, include_log=False):
        newest[task.title] = max(newest.get(task.title, 0.0), _ts_to_float(task.created_at))
    return newest


async def retry_failed_tasks(store: TaskStore, workflow: TaskWorkflowService) -> int:
    """Queue the failed tasks that are due, the ones that waited longest first. Returns how many."""
    from tasks.review_autopilot import ACTOR, _save_if_unchanged

    now = time.time()
    waiting = [t for t in await store.list_all(status=TaskStatus.FAILED, limit=_SCAN) if due(t, now)]
    newest = await _newest_by_title(store) if waiting else {}
    waiting = [t for t in waiting if newest.get(t.title, 0.0) <= _ts_to_float(t.created_at)]

    def again(task: Task) -> Any:
        number, why = _retries(task) + 1, (task.error_message or "no reason recorded")[:300]
        workflow.retry(task, actor=ACTOR, reset_auto_retry=False)
        task.auto_retry_count += 1
        task.add_log(f"Tried again automatically ({number} of {MAX_RETRIES}). It had failed: {why}",
                     event_type=RETRIED, actor=ACTOR, task_status=task.status)

    retried = 0
    for task in sorted(waiting, key=lambda t: _ts_to_float(t.updated_at))[:_PER_PASS]:
        try:
            retried += await _save_if_unchanged(store, task, again)
        except Exception:
            log.exception("Failed-task retry: could not queue %s", task.task_id)
    return retried
