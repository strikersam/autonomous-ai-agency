"""tasks/heartbeat.py — the two public heartbeats run a waiting task like the dispatcher does.

``/api/autonomy/tick`` and the background cycle of ``/api/autonomy/status`` used to hand the
task straight to the internal agent. That skipped the approval gate, so work that spends
money could run without anyone's approval.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from packages.ai.agent_budget import agent_scope
from packages.config.autonomy_limits import kill_switch_engaged
from services.company_cleanup import filter_orphaned_tasks
from services.process_role import worker_does_the_work
from tasks.models import Task
from tasks.service import TaskExecutionCoordinator

log = logging.getLogger("qwen-proxy")

_current: asyncio.Task[Task] | None = None  # at most one run is started by a heartbeat at a time


def _busy() -> bool:
    return _current is not None and not _current.done() and _current.get_loop() is asyncio.get_running_loop()


async def _next_task(store: Any, intake_timeout_s: float, status: dict[str, object]) -> Task | None:
    """The first waiting task; with none, one made from the oldest open GitHub issue."""
    pending = await store.list_pending(limit=1)
    if not pending:
        from tasks.issue_intake import create_task_from_oldest_open_issue

        try:
            created, details = await create_task_from_oldest_open_issue(store=store, timeout=intake_timeout_s)
            status.update(details)
            if created:
                pending = await store.list_pending(limit=1)
        except Exception as exc:
            status["direct_task_error"] = str(exc)[:100]
    runnable = await filter_orphaned_tasks(store, pending)  # cancels those of a deleted company
    return runnable[0] if runnable else None


def _runs_started(task: Task) -> int:
    return sum(entry.event_type == "execution_context" for entry in task.execution_log)


def _report_crash(run: asyncio.Task[Task]) -> None:
    if not run.cancelled() and run.exception() is not None:
        log.error("Heartbeat: the run crashed", exc_info=run.exception())


async def run_next_task(store: Any, *, workspace_root: str, wait_s: float, intake_timeout_s: float) -> dict[str, object]:
    """Run one waiting task and report on it. After *wait_s* it goes on in the background."""
    global _current
    if kill_switch_engaged():
        return {"ran": False, "skipped": "kill switch engaged"}
    if worker_does_the_work():
        return {"ran": False, "skipped": "the worker runs the tasks"}
    if _busy():
        return {"ran": False, "skipped": "the task of an earlier heartbeat is still running"}
    status: dict[str, object] = {"ran": False}
    task = await _next_task(store, intake_timeout_s, status)
    if task is None:
        return {**status, "pending_count": 0}
    status.update(task_id=task.task_id, task_title=task.title[:60])
    if _busy():  # another heartbeat was faster
        return {**status, "skipped": "the task of an earlier heartbeat is still running"}
    before = _runs_started(task)
    coordinator = TaskExecutionCoordinator(store=store, workspace_root=workspace_root)
    with agent_scope(task.agent_id or "task-dispatcher"):  # its model use counts for the agent
        run = _current = asyncio.create_task(coordinator.execute(task.task_id))
    run.add_done_callback(_report_crash)
    done, _ = await asyncio.wait({run}, timeout=wait_s)
    if not done:
        return {**status, "ran": True, "result_status": "running"}
    try:
        ended = run.result()
    except Exception as exc:
        return {**status, "error": str(exc)[:200]}
    if ended.requires_approval and not ended.execution_approved:
        return {**status, "skipped": "waits for approval"}
    if _runs_started(ended) <= before:
        return {**status, "skipped": "task already running elsewhere, or deferred"}
    return {**status, "ran": True, "result_status": ended.status.value,
            "result_error": (ended.error_message or "")[:100]}
