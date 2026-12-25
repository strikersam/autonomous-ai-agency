"""services/workflow_run_guards.py — state guards of a ``WorkflowRun`` under the durable queue.

Kept out of ``workflow_orchestrator.py`` (past the file size limit). Three guards (issue 2036):

* attempt identity: each ``_execute_golden_path`` call owns the run through a token; when the
  supervisor abandons a hung attempt (or a newer attempt starts) the old token is revoked, so a
  handler that ignored cancellation cannot publish its late outcome over the recorded failure;
* the approval is written before a durable job can resume the run;
* a takeover loads its checkpoint by run id, not from the bounded startup scan.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

log = logging.getLogger("qwen-proxy")

_SETTLED = ("done", "failed", "cancelled")


class ApprovalNotPersisted(RuntimeError):
    """The approval could not be saved, so the run was neither approved nor queued."""


class RejectionNotPersisted(RuntimeError):
    """The rejection could not be saved, so the run is still waiting for approval."""


def begin_attempt(run: Any) -> object:
    """Make the caller the only attempt allowed to publish state for *run*; returns its token."""
    token = object()
    run._attempt = token
    return token


def revoke_attempt(run: Any) -> None:
    """Stop the attempt currently executing *run* from publishing anything more."""
    run._attempt = None


def is_current(run: Any, token: object) -> bool:
    """True while *token* is the attempt that owns *run*."""
    return getattr(run, "_attempt", None) is token


_APPROVAL_LOCKS: dict[str, tuple[asyncio.Lock, int]] = {}  # run id -> (lock, callers holding or waiting)


async def approve_and_persist(store: Any, run_id: str, approve: Callable[[], Any]) -> Any:
    """Run *approve* and save the run it returns, one approval of *run_id* at a time (#2080).

    Without the lock a second approval could set the fields while the first one's save was in
    flight, and the first one's failure would then undo an approval that was saved.
    """
    lock, users = _APPROVAL_LOCKS.get(run_id, (asyncio.Lock(), 0))
    _APPROVAL_LOCKS[run_id] = (lock, users + 1)
    try:
        async with lock:
            run = approve()
            await persist_approval(store, run)
            return run
    finally:
        lock, users = _APPROVAL_LOCKS[run_id]
        if users <= 1:
            del _APPROVAL_LOCKS[run_id]
        else:
            _APPROVAL_LOCKS[run_id] = (lock, users - 1)


async def persist_approval(store: Any, run: Any) -> None:
    """Write the approved *run* before a durable job can resume it; raises when it is not saved.

    ``OrchestratorCheckpointStore.save`` swallows write errors, so the raising ``save_strict`` is
    used where the store has one. On failure the in-memory approval is undone, so the run stays
    parked exactly as before the call and the approval can be retried. An approval this run
    already had saved is put back rather than cleared.
    """
    strict = getattr(store, "save_strict", None)
    previous = getattr(run, "_saved_approval", (False, None, None))
    try:
        # captured before the await: an unlocked approve() may change the fields during the save
        written = tuple(getattr(run, f, None) for f in ("approved", "approved_by", "approved_at"))
        await (strict(run) if callable(strict) else store.save(run))
        run._saved_approval = written
    except Exception as exc:
        run.approved, run.approved_by, run.approved_at = previous
        log.warning("WorkflowOrchestrator: approval of run %s could not be saved; not queued",
                    run.run_id, exc_info=True)
        raise ApprovalNotPersisted(f"approval of run {run.run_id} could not be saved") from exc


async def reject_and_persist(store: Any, run: Any, rejected_by: str) -> None:
    """Close *run*, parked at the approval gate, as cancelled and save it.

    Raises ``ValueError`` when the run is not waiting for a decision, and
    ``RejectionNotPersisted`` when the save failed: the run is then parked again, because a
    restart would bring the approval request back. The status changes before the save, so an
    approval that arrives meanwhile is refused.
    """
    if run.status != "awaiting_approval":
        raise ValueError(f"already {run.status}")
    if run.approved:
        raise ValueError("already approved")
    previous_error = run.error
    run.status, run.error = "cancelled", f"Rejected by {rejected_by}"
    strict = getattr(store, "save_strict", None)
    try:
        await (strict(run) if callable(strict) else store.save(run))
    except Exception as exc:
        if run.status == "cancelled":  # not taken over meanwhile (operator resume)
            run.status, run.error = "awaiting_approval", previous_error
        log.warning("WorkflowOrchestrator: rejection of run %s could not be saved",
                    run.run_id, exc_info=True)
        raise RejectionNotPersisted(f"rejection of run {run.run_id} could not be saved") from exc


async def load_in_flight_snapshot(store: Any, run_id: str) -> dict[str, Any] | None:
    """The checkpoint snapshot of *run_id* while it is still in flight, looked up by id.

    The startup scan (``restore_in_flight_runs``) is bounded, so a run outside it would read as
    missing. A settled checkpoint answers ``None``, as before. Store errors propagate.
    """
    load = getattr(store, "load", None)
    if callable(load):
        doc = await load(run_id)
    else:  # a store without a by-id lookup
        doc = next((d for d in await store.restore_in_flight_runs() if d.get("run_id") == run_id), None)
    snapshot = (doc or {}).get("snapshot")
    if not snapshot or (doc.get("status") or snapshot.get("status")) in _SETTLED:
        return None
    return snapshot
