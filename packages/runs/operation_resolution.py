"""packages/runs/operation_resolution.py — a person settles an operation recovery could not.

Recovery parks a root (``waiting_for_approval``, reason ``uncertain_side_effect``) when an
operation's outcome is unknown: the worker died inside the call and no reconciler could
tell whether the remote effect happened. A person then says what happened:

* ``happened=True``: the operation is committed. The step that ran it resumes and its
  ledger replay check skips the effect, so it is not repeated. Accepted at any time.
* ``happened=False``: the operation is failed, so the step may run it again. Accepted
  only when a reconciler that reads the remote side answered "not done"
  (``remote_not_done_at``). A newer lease token shows only that the old holder lost the
  lease, not that its call stopped; a passed ``op_deadline`` is only the local timeout,
  and the remote service can still complete the request after it. Without such a report
  the only choices are ``happened=True`` or cancelling the run.

The root resumes (the worker's ``approval_decided`` path) once no operation of the run is
still ``executing``. A cancel or a passed deadline settles the run instead; nothing here
resumes it.
"""
from __future__ import annotations

import logging

from packages.runs.models import OperationRecord, OperationState, RunState
from packages.runs.operations import OperationLedger
from packages.runs.redaction import redact_text
from packages.runs.store import RunStore

log = logging.getLogger("qwen-proxy")

UNCERTAIN_SIDE_EFFECT = "uncertain_side_effect"


class ResolveRefused(Exception):
    """The resolution is not allowed now (the API answers 409)."""


async def operations_resolved(store: RunStore, run_id: str) -> bool:
    """True when no operation of the run is still ``executing`` or ``pending``."""
    return not any(op.state in (OperationState.EXECUTING, OperationState.PENDING)
                   for op in await OperationLedger(store).list(run_id))


async def resolve_operation(store: RunStore, run_id: str, op_id: str, happened: bool,
                            resolver: str, note: str = "") -> OperationRecord:
    """Record what a person says happened to *op_id*; see the module doc.

    Raises ``KeyError`` (unknown run or operation) or ``ResolveRefused``.
    """
    if not resolver or not resolver.strip():
        raise ResolveRefused("a named resolver is required")
    run = await store.get(run_id)
    doc = await store.operations.get(op_id)
    if run is None or doc is None or doc.get("run_id") != run_id:
        raise KeyError(op_id)
    if run.state is not RunState.WAITING_FOR_APPROVAL or run.waiting_reason != UNCERTAIN_SIDE_EFFECT:
        raise ResolveRefused("the run is not parked on an uncertain operation")
    op = OperationRecord.model_validate(doc)
    if op.state is not OperationState.EXECUTING:
        raise ResolveRefused(f"the operation is already {op.state.value}")
    if not happened and op.remote_not_done_at is None:
        raise ResolveRefused("no reconciler has reported that this operation did not happen; "
                             "resolve it as happened, or cancel the run")
    ledger = OperationLedger(store)
    applied = (await ledger.commit(op, "resolved: happened") if happened
               else await ledger.fail(op, "resolved: did not happen"))
    if not applied:
        raise ResolveRefused("the operation was settled meanwhile")
    who = redact_text(resolver)[:200]
    await store.operations.compare_and_set(op_id, {}, {"resolver": who})
    await store.append_event(run_id, "operation_resolved", {
        "op_id": op_id, "tool": op.tool, "happened": happened,
        "note": redact_text(note)[:1000] if note else None}, actor=who)
    log.info("runs: %s resolved operation %s of %s as %s", who, op_id, run_id,
             "happened" if happened else "not happened")
    return OperationRecord.model_validate(await store.operations.get(op_id) or doc)
