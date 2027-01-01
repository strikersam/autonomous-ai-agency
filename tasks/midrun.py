"""tasks/midrun.py — what a person asks for while an agent is working on the task.

A run holds its own copy of the task and saves the whole of it, so a comment, follow-up
or Retry stored in the meantime was overwritten and never acted on. The run now takes
over what was added before each save, and a request to run again starts one more run
when it ends. Until then ``rerun_requested`` tells the board that an agent is still on it.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from tasks.models import Task, TaskStatus

log = logging.getLogger("qwen-proxy")

_PENDING_SCAN = 200


def arm_run(task: Task) -> None:
    """Queue *task*; when an agent has it now, for another run after this one."""
    parked = task.requires_approval and not task.execution_approved  # no agent has it
    if task.status is TaskStatus.IN_PROGRESS and not task.pending_agent_run and not parked:
        task.rerun_requested = True
    task.pending_agent_run = True


async def save_start(store: Any, task: Task, must_ask: Callable[[Task], bool] | None = None) -> None:
    """A run's first save: keep comments added since it read the task. It is the run they ask for.

    The approval gate came before them. When they make the task one that *must_ask* first, they are
    stored for one more run, which passes the gate, and this run does not see them.
    """
    before = task.comments
    if (stored := await _stored(store, task)) is not None:
        _add_comments(task, stored)
    held = must_ask is not None and len(task.comments) > len(before) and must_ask(task)
    if held:
        task.rerun_requested = task.pending_agent_run = True
    await store.update(task)
    if held:
        task.comments = before


async def save_running(store: Any, task: Task) -> None:
    """Save *task* from its run without losing what was added to it meanwhile."""
    await _take_over(store, task)
    await store.update(task)


async def finish(store: Any, workflow: Any, task: Task) -> None:
    """Before the run's last save: take over what was added and queue the run asked for."""
    await _take_over(store, task)
    if task.status is TaskStatus.WONT_DO:
        task.pending_agent_run = False  # closed meanwhile; left on, a later comment would not reopen it
    elif task.rerun_requested:
        workflow.retry(task, actor="system:coordinator")
    task.rerun_requested = False


async def clear_dead(store: Any, active: set[str]) -> None:
    """Tasks whose run died (a restart) with a request to run again only wait now."""
    for task in await store.list_pending(limit=_PENDING_SCAN):
        if not task.rerun_requested or task.task_id in active or await store._run_lease_live(task.task_id):
            continue
        # Read again: the run may have ended, and saved the task, since it was listed.
        current, version = await store.get_with_version(task.task_id)
        if current is not None and current.rerun_requested:
            current.rerun_requested = False
            await store.update_if(current, version)  # refused when saved meanwhile: the next pass looks again


async def _stored(store: Any, task: Task) -> Task | None:
    try:
        return await store.get(task.task_id)
    except Exception:
        log.warning("Task %s: could not read what was added during its run", task.task_id, exc_info=True)
        return None


def _add_comments(task: Task, stored: Task) -> None:
    from tasks.store import _ts_to_float

    known = {comment.comment_id for comment in task.comments}
    added = [comment for comment in stored.comments if comment.comment_id not in known]
    if added:
        task.comments = sorted([*task.comments, *added], key=lambda c: _ts_to_float(c.created_at))


async def _take_over(store: Any, task: Task) -> None:
    stored = await _stored(store, task)
    if stored is None:
        return
    _add_comments(task, stored)
    if stored.rerun_requested:
        task.rerun_requested = task.pending_agent_run = True
        task.model_preference = stored.model_preference
        task.agent_id = stored.agent_id
