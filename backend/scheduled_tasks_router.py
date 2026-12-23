"""backend/scheduled_tasks_router.py — admin view of scheduled loops and in-flight runs.

    GET  /api/admin/scheduled-tasks                    — loop fleet + in-flight runs
    POST /api/admin/scheduled-tasks/runs/{run_id}/stop — stop one run (``confirm: true``)

The loop fleet is read from ``loops/registry.yaml`` through the existing loader in
``agent/loop_registry.py``. In-flight work is every non terminal run in the durable
run store. Stopping reuses ``packages.runs.tree.cancel_tree``, the same cancellation
the runs API and the composer use: the run and its descendants are flagged, runs with
no worker settle to ``cancelled`` (their task to ``wont_do``) at once, and a running
one is left to its worker, which sees the flag. Admin only: the view spans every
owner's work and the system's own loops.
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StrictBool

from agent.loop_registry import LoopSpec, load_registry
from packages.config import runs_settings
from packages.runs.models import TERMINAL_STATES, RunRecord, RunState
from packages.runs.store import get_run_store
from packages.runs.tree import cancel_tree
from tasks.api import _invalidate_task_caches, _user_id
from tasks.models import Task, TaskStatus
from tasks.store import get_task_store

log = logging.getLogger("qwen-proxy")

_ACTIVE_STATES = tuple(s for s in RunState if s not in TERMINAL_STATES)
_WAITING_STATES = frozenset({RunState.QUEUED, RunState.RETRYING})
_PER_STATE_LIMIT = 200
_MAX_IN_FLIGHT = 200
_DEFAULT_REASON = "stopped from the scheduled tasks view"


class InFlightRun(BaseModel):
    """One non terminal run, with the title of the task it executes."""

    run_id: str
    task_id: str | None
    task_title: str | None
    task_missing: bool = Field(default=False, description="True when the task was deleted.")
    state: RunState
    owner_id: str | None
    initiated_by: str | None
    agent_id: str | None
    cancel_requested: bool
    created_at: float
    updated_at: float


class ScheduledTasksView(BaseModel):
    """Answer of ``GET /api/admin/scheduled-tasks``."""

    loops: list[LoopSpec]
    loops_error: bool = Field(description="True when loops/registry.yaml could not be loaded.")
    in_flight: list[InFlightRun]
    ledger_enabled: bool = Field(description="False: runs are not recorded, so none can be listed.")


class StopRequest(BaseModel):
    """Body of the stop action. ``confirm`` must be ``true`` or the request is rejected."""

    confirm: StrictBool = False
    reason: str = Field(default="", max_length=500)


class StopResult(BaseModel):
    """Answer of the stop action."""

    run_id: str
    state: RunState
    cancel_requested: bool
    settled: bool
    flagged: list[str] = Field(description="Runs (this one and descendants) newly flagged.")


async def _loops() -> tuple[list[LoopSpec], bool]:
    try:
        return list((await load_registry()).loops), False
    except Exception:
        log.exception("scheduled tasks: could not load the loop registry")
        return [], True


async def _active_runs() -> list[RunRecord]:
    store = get_run_store()
    runs: list[RunRecord] = []
    for state in _ACTIVE_STATES:
        runs.extend(await store.list(state=state, limit=_PER_STATE_LIMIT))
    runs.sort(key=lambda r: r.updated_at, reverse=True)
    return runs


async def _task(task_id: str | None) -> tuple[Task | None, bool]:
    """The task, and whether it is gone (not merely unreadable)."""
    if not task_id:
        return None, False
    try:
        task = await get_task_store().get(task_id)
    except Exception:
        log.warning("scheduled tasks: could not read task %s", task_id, exc_info=True)
        return None, False
    return task, task is None


async def _in_flight() -> list[InFlightRun]:
    out: list[InFlightRun] = []
    for run in await _active_runs():
        if len(out) == _MAX_IN_FLIGHT:
            break
        task, missing = await _task(run.task_id)
        if task is not None and task.status == TaskStatus.FAILED and run.state in _WAITING_STATES:
            continue  # kept so a retry can resume it; nothing is waiting to happen
        # A workflow step's run is stored before its task is, so absence proves nothing there.
        missing = missing and not run.parent_run_id
        out.append(InFlightRun(
            run_id=run.run_id, task_id=run.task_id, task_title=task.title if task is not None else None, task_missing=missing,
            state=run.state, owner_id=run.owner_id, initiated_by=run.initiated_by,
            agent_id=run.agent_id, cancel_requested=run.cancel_requested,
            created_at=run.created_at, updated_at=run.updated_at,
        ))
    return out


def build_scheduled_tasks_router(get_current_user: Callable[..., Any]) -> APIRouter:
    """The ``/api/admin/scheduled-tasks`` router, every route admin only."""

    async def admin_user(user: Any = Depends(get_current_user)) -> Any:
        from backend.company_api import _is_admin

        if not _is_admin(user):
            raise HTTPException(status_code=403, detail="Admin role required")
        return user

    router = APIRouter(prefix="/api/admin/scheduled-tasks", tags=["scheduled-tasks"])

    @router.get("", response_model=ScheduledTasksView)
    async def list_scheduled_tasks(user: Any = Depends(admin_user)) -> ScheduledTasksView:
        """Every catalogued loop and every non terminal run."""
        loops, loops_error = await _loops()
        try:
            in_flight = await _in_flight()
        except Exception as exc:
            log.exception("scheduled tasks: could not list in-flight runs")
            raise HTTPException(status_code=500, detail="Could not list in-flight runs") from exc
        return ScheduledTasksView(loops=loops, loops_error=loops_error, in_flight=in_flight,
                                  ledger_enabled=runs_settings.runs_ledger_enabled())

    @router.post("/runs/{run_id}/stop", response_model=StopResult)
    async def stop_run(run_id: str, body: StopRequest,
                       user: Any = Depends(admin_user)) -> StopResult:
        """Stop a run and its descendants. Rejected unless ``confirm`` is true."""
        if not body.confirm:
            raise HTTPException(status_code=400, detail="Stopping a run requires confirm: true")
        store = get_run_store()
        run = await store.get(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if run.is_terminal:
            raise HTTPException(status_code=409, detail="Run already finished")
        flagged = await cancel_tree(store, run_id, reason=body.reason.strip() or _DEFAULT_REASON,
                                    actor=f"user:{_user_id(user)}", task_store=get_task_store())
        _invalidate_task_caches()
        now = await store.get(run_id) or run
        return StopResult(run_id=run_id, state=now.state, cancel_requested=now.cancel_requested,
                          settled=now.is_terminal, flagged=flagged)

    return router
