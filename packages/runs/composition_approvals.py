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
import time
from typing import Any

from packages.config import runs_settings
from packages.runs.approvals import (RUN_APPROVALS, ApprovalRecord, ApprovalState, RunApprovals,
                                     target_digest)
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
    """Digest of what the approval allows: the workflow, and every finished child's output.

    The workflow part is the identity registered now (``workflow_identity``): after a
    deploy that changed the workflow, a grant given for the old one no longer matches,
    so the parked run asks again instead of running the changed step on the old grant.
    """
    from packages.runs.workflow_identity import identity_of

    root = await store.get(run_id)
    workflow = (getattr(root, "dispatch", None) or {}).get("workflow")
    items: list[list[Any]] = [["~workflow", workflow, identity_of(workflow)]]
    for child in await store.list(parent_run_id=run_id, limit=500):
        if child.state is not RunState.SUCCEEDED:
            continue
        stored = (await store.runs.get(child.run_id) or {}).get("step_result")
        output = stored.get("output") if isinstance(stored, dict) else None
        if stored is None:  # written before results were stored on the record
            for event in await store.list_events(child.run_id, limit=1000):
                if event.kind == "step_result":
                    output = event.data.get("output")
        items.append([child.phase, output])
    items.sort(key=lambda i: str(i[0]))
    raw = json.dumps(items, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def _matching(store: RunStore, run_id: str, digest: str, step: str) -> list[dict[str, Any]]:
    """Approval records of this run for *step* and this exact action digest."""
    want = target_digest(_target(step))
    return [d for d in await store.table(RUN_APPROVALS).find({"run_id": run_id})
            if d.get("action_hash") == digest and d.get("target_digest") == want]


def _live(docs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The live (pending and unexpired) request among *docs*, else None."""
    now = time.time()
    for doc in docs:
        if doc.get("state") == "pending" and float(doc.get("expires_at") or 0) > now:
            return doc
    return None


async def ensure_requested(store: RunStore, run_id: str, step: str) -> str | None:
    """Open (or reuse) a live approval for the run's current action; its id. Never raises.

    Idempotent and safe to call on every scan: a failed lookup or insert returns None and
    the next scan tries again; an expired request is replaced by a new one.
    """
    if not runs_settings.durable_approvals_enabled():
        return None
    try:
        digest = await action_digest(store, run_id)
        docs = await _matching(store, run_id, digest, step)  # one read decides both below
        existing = _live(docs)
        if existing is not None and existing.get("announced") is True:
            return str(existing.get("approval_id"))
        if existing is not None:  # inserted, but its opener stopped before announcing it
            return await RunApprovals(store).request(
                run_id, digest, _target(step), f"approve step {step} of this composition",
                approval_id=str(existing.get("approval_id")))
        # The id is derived from what is being approved and how many requests came
        # before, read from the same snapshot that found none live: workers that renew
        # at the same moment either see the same snapshot (same id, one insert) or see
        # the other's request (and reuse it).
        generation = len(docs)
        key = f"{run_id}|{digest}|{step}|{generation}"
        approval_id = "apr_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        return await RunApprovals(store).request(
            run_id, digest, _target(step), f"approve step {step} of this composition",
            approval_id=approval_id)
    except Exception:
        log.exception("composition approvals: request for %s/%s failed", run_id, step)
        return None


async def bound_decision(store: RunStore, run_id: str, step: str) -> bool | None:
    """The decision stored for *step* on the current action: True, False or None (none).

    Read from the approval records themselves, so it holds even when the composer's
    decision event was never written (a crash between the two writes).
    """
    digest = await action_digest(store, run_id)
    approvals = RunApprovals(store)
    if await approvals.check(run_id, digest, _target(step)):
        return True
    if any(d.get("state") == "denied" for d in await _matching(store, run_id, digest, step)):
        return False
    return None


GATE_PASSED = "approval_gate_passed"


async def consume_gate(store: RunStore, run_id: str, step: str) -> bool | None:
    """The gate decision for *step*, made once and then remembered.

    The first time the gate opens under a record bound to the current action, that
    approval record is marked ``gate_passed`` (and an ``approval_gate_passed`` event is
    written for the history). Later passes trust the mark, read from the approval table
    (not from the event log, which can outgrow any read window): steps after the gate
    change the live digest, so re-deriving would ask again for an action that already ran.
    """
    from packages.runs.workflow_identity import identity_of_run

    want = target_digest(_target(step))
    table = store.table(RUN_APPROVALS)
    # The mark holds only for the workflow that passed the gate: a step after it that is
    # retried after a deploy changed the workflow must not run on the old approval.
    identity = await identity_of_run(store, run_id)
    if any(d.get("gate_passed") and d.get("target_digest") == want
           and d.get("gate_identity") == identity
           for d in await table.find({"run_id": run_id})):
        return True
    decision = await bound_decision(store, run_id, step)
    if decision:
        digest = await action_digest(store, run_id)
        for doc in await _matching(store, run_id, digest, step):
            if doc.get("state") == "approved":
                await table.compare_and_set(str(doc["approval_id"]), {"state": "approved"},
                                            {"gate_passed": True, "gate_identity": identity})
        await store.append_event(run_id, GATE_PASSED, {"step": step, "action_hash": digest},
                                 actor="composer")
    return decision


async def _deliver(store: RunStore, run_id: str, step: str, approved: bool, actor: str,
                   action_hash: str) -> None:
    """Record the decision where the composer reads it, once per action (idempotent).

    Keyed by the action it approves, not only the step: a replacement request (the old
    grant went stale) is a new action, so its decision is written although an older
    decision for the same step exists.
    """
    from packages.runs.composer import Composer

    kind = "approval_granted" if approved else "approval_denied"
    if await store.latest_event(run_id, (kind,), {"step": step, "action_hash": action_hash}) is None:
        await Composer(store).approve(run_id, step, approved=approved, actor=actor,
                                      action_hash=action_hash)


async def plain_decision(store: RunStore, run_id: str, step: str) -> bool | None:
    """The latest plain decision event for *step*, if given for the current workflow.

    Searched over the whole log. A decision recorded for another workflow identity (a
    deploy changed the workflow since, or it predates identities) is stale: None.
    """
    from packages.runs.workflow_identity import identity_of_run

    event = await store.latest_event(run_id, ("approval_granted", "approval_denied"),
                                     {"step": step})
    if event is None or event.data.get("workflow_identity") != await identity_of_run(store, run_id):
        return None
    return event.kind == "approval_granted"


async def _plain_decided(store: RunStore, run_id: str, step: str) -> bool:
    """``decided`` without durable approvals: a current decision, else ask again once."""
    from packages.runs.workflow_identity import identity_of_run

    if await plain_decision(store, run_id, step) is not None:
        return True
    stale = await store.latest_event(run_id, ("approval_granted", "approval_denied"),
                                     {"step": step})
    if stale is None:
        return False  # never decided: the composer's own request stands
    identity = await identity_of_run(store, run_id)
    asked = await store.latest_event(run_id, ("approval_requested",),
                                     {"step": step, "workflow_identity": identity})
    if asked is None or asked.seq < stale.seq:
        await store.append_event(run_id, "approval_stale", {
            "step": step, "workflow_identity": identity,
            "detail": "the decision was given for a workflow that has changed; a new one is needed"},
            actor=ACTOR)
        await store.append_event(run_id, "approval_requested",
                                 {"step": step, "workflow_identity": identity}, actor=ACTOR)
    return False


async def decided(store: RunStore, run: Any) -> bool:
    """True when the parked root may resume: its step was approved or denied.

    With durable approvals the approval record decides (bound to the current action);
    a missing decision event is delivered here. Otherwise a live request is ensured, so
    a failed or expired request is reopened on the next scan, and False is returned.
    """
    step = waiting_step(run)
    if step is None:
        return False
    if not runs_settings.durable_approvals_enabled():
        return await _plain_decided(store, run.run_id, step)
    if not await _deliver_announcements(store, run.run_id, step):
        return False  # retried on the next scan, before the run may resume
    decision = await bound_decision(store, run.run_id, step)
    if decision is not None:
        await _deliver(store, run.run_id, step, decision, ACTOR,
                       await action_digest(store, run.run_id))
        return True
    await _note_stale(store, run.run_id, step)
    await ensure_requested(store, run.run_id, step)
    return False


async def _deliver_announcements(store: RunStore, run_id: str, step: str) -> bool:
    """Write any request event of *step* never delivered, decided or not; True when all are.

    Never raises. False keeps the run parked so the next scan tries again: once it
    resumes, nothing would come back to write the event.
    """
    try:
        approvals = RunApprovals(store)
        for doc in await store.table(RUN_APPROVALS).find({"run_id": run_id}):
            if doc.get("target_digest") == target_digest(_target(step)):
                await approvals.deliver_announcement(doc)
        return True
    except Exception:
        log.exception("composition approvals: announcing %s/%s failed", run_id, step)
        return False


async def _note_stale(store: RunStore, run_id: str, step: str) -> None:
    """Report (once per digest) a grant that no longer matches the current action."""
    events = await store.recent_events(run_id)
    if not any(e.kind == "approval_granted" and e.data.get("step") == step for e in events):
        return
    digest = await action_digest(store, run_id)
    if any(e.kind == "approval_stale" and e.data.get("action_hash") == digest for e in events):
        return
    await store.append_event(run_id, "approval_stale", {
        "step": step, "action_hash": digest,
        "detail": "the approval does not match the current action; a new one is needed"},
        actor=ACTOR)


async def decide(store: RunStore, run_id: str, approval_id: str, approve: bool,
                 resolver: str, note: str | None = None) -> ApprovalRecord:
    """Decide a composition step approval and record it where the composer reads it.

    Retry safe: when the record already holds this same decision (an earlier call
    stored it and stopped before delivering it), the stored decision is delivered and
    returned unchanged (resolver, target and digest are not rewritten).
    ``KeyError`` for an unknown approval or one of another run; ``ApprovalError`` (from
    ``RunApprovals.decide``) when it is expired or holds the other decision.
    """
    approvals = RunApprovals(store)
    record = await approvals.get(approval_id)
    if record is None or record.run_id != run_id or record.target.get("kind") != "composition_step":
        raise KeyError(approval_id)
    wanted = ApprovalState.APPROVED if approve else ApprovalState.DENIED
    if record.state is wanted:
        decided_record = record
    else:
        decided_record = await approvals.decide(approval_id, approve, resolver, note)
    await _deliver(store, run_id, str(record.target.get("step")), approve,
                   decided_record.resolver or resolver, record.action_hash)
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
