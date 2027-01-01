"""tasks/failed_retry.py — a failed task gets another try without anybody pressing Retry.

The only place that does this, called by the store's reconciler every few minutes. Until
2026-12-31 the reconciler used up all five tries within about an hour, so an outage of two
hours left the task Failed for good, and it also ran again what a person had failed or what
only a person may approve, such as a purchase.

The waits are 2 and 10 minutes for a short hiccup, then 1, 2 and 4 hours. The count is the
task's ``auto_retry_count``, which a person's Retry sets back to 0. Left alone are: portfolio
ideas (``portfolio_intake.retry_failed`` has them), work that only a person may approve, a
task a person moved to Failed, one that ``services/self_heal.py`` retired (at the limit), and
one that a newer task with the same title replaces.
"""
from __future__ import annotations

import logging
import time

from tasks.models import Task, TaskStatus
from tasks.store import TaskStore, _ts_to_float
from tasks.verification import is_human_actor

log = logging.getLogger("qwen-proxy")

RETRIED = "failed_task_retried"
ACTOR = "system:reconciler"
WAITS_S = (120.0, 600.0, 3600.0, 7200.0, 14400.0)
_PER_PASS = 3
_PAGE = 200
_MAX_PAGES = 25


def _failed_by_a_person(task: Task) -> bool:
    from tasks.review_autopilot import _AGENT_ID

    moved = next((e for e in reversed(task.execution_log) if e.event_type == "status_changed"), None)
    return moved is not None and is_human_actor(moved.actor) and not _AGENT_ID.fullmatch(moved.actor or "")


def due(task: Task, now: float) -> bool:
    """Whether the failed *task* may be tried again and has waited long enough."""
    from tasks.service import only_a_person_may_approve

    wait = WAITS_S[min(task.auto_retry_count, len(WAITS_S) - 1)]
    return (task.status is TaskStatus.FAILED and task.source != "portfolio"
            and now - _ts_to_float(task.updated_at) >= wait
            and not _failed_by_a_person(task) and not only_a_person_may_approve(task))


async def _find_due(store: TaskStore, cap: int, active: set[str], now: float) -> list[Task]:
    """The tasks to queue in this pass. Reads on page by page: many failed tasks are never due."""
    found: list[Task] = []
    for page in range(_MAX_PAGES):
        tasks = await store.list_failed(below_retries=cap, limit=_PAGE, offset=page * _PAGE)
        for task in tasks:
            if task.task_id not in active and due(task, now) and not await store.has_newer_copy(task):
                found.append(task)
                if len(found) == _PER_PASS:
                    return found
        if not tasks:
            break
    return found


async def retry_failed_tasks(store: TaskStore, *, cap: int, active: set[str] | None = None) -> int:
    """Queue up to three failed tasks that are due, the ones that waited longest first. Returns how many."""
    from tasks.review_autopilot import _save_if_unchanged
    from tasks.service import TaskWorkflowService

    workflow, now, retried = TaskWorkflowService(store=store), time.time(), 0

    def again(task: Task) -> None:
        why = (task.error_message or "no reason recorded")[:300]
        workflow.retry(task, actor=ACTOR, reset_auto_retry=False)
        task.auto_retry_count += 1
        task.add_log(f"Tried again automatically ({task.auto_retry_count} of {cap}). It had failed: {why}",
                     event_type=RETRIED, actor=ACTOR, task_status=task.status)

    for task in await _find_due(store, cap, active or set(), now):
        try:
            retried += await _save_if_unchanged(store, task, again)
        except Exception:
            log.exception("Failed-task retry: could not queue %s", task.task_id)
    return retried
