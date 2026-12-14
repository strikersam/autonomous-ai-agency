"""packages/runs/composition_approvals.py — approvals of composition steps, bound to the action.

A composition that reaches an approval step parks (``waiting_reason=approval:<step>``).
The worker then opens a ``RunApprovals`` record whose ``action_hash`` is a digest of the
outputs of every step that finished before it — the evidence the approver is shown and
the inputs of whatever the approval gates. The run resumes only when ``check`` finds an
unexpired approval with that same hash and target, so an approval cannot carry over to
different inputs (for example after a recovered step produced a different result):
the stale approval is reported and a new one is requested.

With ``RUNS_DURABLE_APPROVALS`` off this degrades to the composer's own event check,
which is how compositions behaved before.
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from packages.config import runs_settings
from packages.runs.approvals import RUN_APPROVALS, ApprovalRecord, RunApprovals, target_digest
from packages.runs.models import RunState
from packages.runs.store import RunStore

log = logging.getLogger("qwen-proxy")
ACTOR = "composition-worker"


def _target(step: str) -> dict[str, Any]:
    return {"kind": "composition_step", "step": step}


def waiting_step(run: Any) -> str | None:
    """The approval step a parked root waits on, else None."""
    if run is None or run.state is not RunState.WAITING_FOR_APPROVAL:
        return None
    reason = run.waiting_reason or ""
    return reason.removeprefix("approval:") if reason.startswith("approval:") else None


async def action_digest(store: RunStore, run_id: str) -> str:
    """Digest of every finished child's phase and recorded output, in phase order."""
    items = []
    for child in await store.list(parent_run_id=run_id, limit=500):
        if child.state is not RunState.SUCCEEDED:
            continue
        output = None
        for event in await store.list_events(child.run_id, limit=1000):
            if event.kind == "step_result":
                output = event.data.get("output")
        items.append([child.phase, output])
    items.sort(key=lambda i: str(i[0]))
    raw = json.dumps(items, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def _open(store: RunStore, run_id: str, digest: str, step: str) -> dict[str, Any] | None:
    table = store.table(RUN_APPROVALS)
    want = target_digest(_target(step))
    for doc in await table.find({"run_id": run_id}):
        if (doc.get("action_hash") == digest and doc.get("target_digest") == want
                and doc.get("state") in ("pending", "approved")):
            return doc
    return None


async def ensure_requested(store: RunStore, run_id: str, step: str) -> str | None:
    """Open (or reuse) the approval for the run's current action; its id. Never raises."""
    if not runs_settings.durable_approvals_enabled():
        return None
    try:
        digest = await action_digest(store, run_id)
        existing = await _open(store, run_id, digest, step)
        if existing is not None:
            return str(existing.get("approval_id"))
        return await RunApprovals(store).request(
            run_id, digest, _target(step), f"approve step {step} of this composition")
    except Exception:
        log.exception("composition approvals: request for %s/%s failed", run_id, step)
        return None


async def decided(store: RunStore, run: Any) -> bool:
    """True when the parked root may resume: denied, or approved for the current action."""
    step = waiting_step(run)
    if step is None:
        return False
    events = await store.list_events(run.run_id, limit=1000)
    mine = [e for e in events if e.data.get("step") == step]
    if any(e.kind == "approval_denied" for e in mine):
        return True
    granted = any(e.kind == "approval_granted" for e in mine)
    if not runs_settings.durable_approvals_enabled():
        return granted
    if not granted:
        return False
    digest = await action_digest(store, run.run_id)
    if await RunApprovals(store).check(run.run_id, digest, _target(step)):
        return True
    if not any(e.kind == "approval_stale" and e.data.get("action_hash") == digest for e in events):
        await store.append_event(run.run_id, "approval_stale", {
            "step": step, "action_hash": digest,
            "detail": "the approval does not match the current action; a new one is needed"},
            actor=ACTOR)
        await ensure_requested(store, run.run_id, step)
    return False


async def decide(store: RunStore, run_id: str, approval_id: str, approve: bool,
                 resolver: str, note: str | None = None) -> ApprovalRecord:
    """Decide a composition step approval and record it where the composer reads it.

    ``KeyError`` for an unknown approval or one of another run; ``ApprovalError`` (from
    ``RunApprovals.decide``) when it is no longer pending or has expired.
    """
    from packages.runs.composer import Composer

    approvals = RunApprovals(store)
    record = await approvals.get(approval_id)
    if record is None or record.run_id != run_id or record.target.get("kind") != "composition_step":
        raise KeyError(approval_id)
    decided_record = await approvals.decide(approval_id, approve, resolver, note)
    await Composer(store).approve(run_id, str(record.target.get("step")), approved=approve,
                                  actor=resolver)
    return decided_record


async def pending(store: RunStore, run_id: str) -> list[ApprovalRecord]:
    """Pending composition step approvals of the run (expired ones are reported expired)."""
    approvals = RunApprovals(store)
    out = []
    for doc in await store.table(RUN_APPROVALS).find({"run_id": run_id, "state": "pending"}):
        record = await approvals.get(str(doc.get("approval_id")))
        if record is not None and record.state.value == "pending":
            out.append(record)
    return out
