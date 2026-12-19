"""packages/runs/control_api.py — operator control of composition workers and approvals.

Routes added to the ``/api/runs`` router (so every one is behind its authentication):

* ``GET  /api/runs/workers``           admin: the fleet switch and the workers seen today
* ``POST /api/runs/workers/command``   admin: ``pause`` / ``resume`` / ``drain``, for one
                                       worker or the whole fleet (a fixed word, never a
                                       shell command)
* ``GET  /api/runs/{run_id}/approvals``             pending step approvals (tenant checked)
* ``POST /api/runs/{run_id}/approvals/{approval_id}`` admin: approve or deny; the decision
                                       is bound to the action hash the approval was opened for
* ``POST /api/runs/{run_id}/operations/{op_id}/resolve`` admin: say whether an operation
                                       recovery could not settle happened (see
                                       ``packages/runs/operation_resolution.py``)

Cancel and retry already exist on the runs router.
"""
from __future__ import annotations

import logging
from typing import Literal

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field

from packages.runs import composition_approvals
from packages.runs.approvals import ApprovalError, ApprovalRecord
from packages.runs.fleet import FleetView, WorkerFleet
from packages.runs.models import OperationRecord
from packages.runs.operation_resolution import ResolveRefused, resolve_operation
from packages.runs.store import get_run_store

log = logging.getLogger("qwen-proxy")


class WorkerCommand(BaseModel):
    """One fleet or worker command."""

    command: Literal["pause", "resume", "drain"]
    worker_id: str | None = Field(default=None, max_length=200)


class CommandResult(BaseModel):
    ok: bool
    command: str
    worker_id: str | None = None


class ApprovalDecision(BaseModel):
    """The operator's decision on one step approval."""

    approve: bool
    note: str | None = Field(default=None, max_length=1000)


class ApprovalList(BaseModel):
    approvals: list[ApprovalRecord]


class OperationResolution(BaseModel):
    """A person's answer for an operation whose outcome recovery could not know."""

    happened: bool
    note: str = Field(default="", max_length=1000)


def _admin(caller) -> None:
    if not caller.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")


def build_routes(caller_dep, owned_run):
    """The route functions, given the runs router's caller dependency and tenant check."""

    async def fleet_view(caller=Depends(caller_dep)) -> FleetView:
        _admin(caller)
        return await WorkerFleet(get_run_store()).view()

    async def fleet_command(body: WorkerCommand, caller=Depends(caller_dep)) -> CommandResult:
        _admin(caller)
        try:
            await WorkerFleet(get_run_store()).command(body.command, caller.actor, body.worker_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Worker not found") from exc
        log.info("runs: %s sent %s to %s", caller.actor, body.command, body.worker_id or "fleet")
        return CommandResult(ok=True, command=body.command, worker_id=body.worker_id)

    async def list_approvals(run_id: str, caller=Depends(caller_dep)) -> ApprovalList:
        store = get_run_store()
        await owned_run(store, run_id, caller)
        return ApprovalList(approvals=await composition_approvals.pending(store, run_id))

    async def decide_approval(run_id: str, approval_id: str, body: ApprovalDecision,
                              caller=Depends(caller_dep)) -> ApprovalRecord:
        _admin(caller)
        store = get_run_store()
        await owned_run(store, run_id, caller)
        try:
            return await composition_approvals.decide(store, run_id, approval_id, body.approve,
                                                      caller.actor, body.note)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Approval not found") from exc
        except ApprovalError as exc:
            raise HTTPException(status_code=409, detail="Approval is no longer open") from exc

    return fleet_view, fleet_command, list_approvals, decide_approval


def build_resolve_route(caller_dep, owned_run):
    """``POST /{run_id}/operations/{op_id}/resolve`` (admin; tenant checked)."""

    async def resolve(run_id: str, op_id: str, body: OperationResolution,
                      caller=Depends(caller_dep)) -> OperationRecord:
        _admin(caller)
        store = get_run_store()
        await owned_run(store, run_id, caller)
        try:
            return await resolve_operation(store, run_id, op_id, body.happened, caller.actor,
                                           body.note)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Operation not found") from exc
        except ResolveRefused as exc:  # authored messages only, no internal detail
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return resolve
