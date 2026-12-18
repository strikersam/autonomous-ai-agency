"""packages/runs/worker.py — the durable worker for long-running compositions.

The canonical path for new long-running work: a ``Composer`` composition (root run plus
child runs in the run store), executed by any number of ``CompositionWorker`` processes
sharing one storage backend. Not a new engine: it reuses ``RunStore``, ``RunLease``,
``LeaseHeartbeat``, ``OperationLedger`` and ``Composer`` and adds only the loop that
decides, deterministically and without any model call, which root to run next.

A worker claims a root by taking its run lease (``run_lease_key``) and writing the new
fencing token onto the record (``lease_token``); the composer then refuses every parent
state move and child result once that token is no longer current, and the operation
ledger refuses a side effect. Between passes the root rests in a waiting state and
holds no worker:

* ``queued``                — runnable now.
* ``retrying``              — runnable once ``not_before`` passed (backoff, or no allowed
                              model provider: ``waiting_reason=waiting_for_provider``).
* ``waiting_for_approval``  — runnable only once a decision is recorded for the step.
* ``running`` & co.         — owned by a live lease; if the lease expired the owner died:
                              the run is recovered (attempt + 1, side effects reconciled,
                              dead letter after ``RUNS_MAX_ATTEMPTS``) and resumed, finished
                              children reused from their records.

The input that rebuilds a root (``dispatch``) is data only, never a credential: workflow
name and a JSON input. Credentials are re-resolved from the environment on resume.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import socket
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from packages.config import runs_settings
from packages.config.autonomy_limits import kill_switch_engaged
from packages.runs import composition_approvals, workflow_identity
from packages.runs.composer import Composer
from packages.runs.fleet import SYNC_EVERY_S, WorkerFleet, sync_platform_controls
from packages.runs.composition import ChildExecutor, CompositionResult, CompositionSpec
from packages.runs.lease import LeaseHeartbeat, RunLease, remaining_s, run_lease_key
from packages.runs.models import RunRecord, RunState
from packages.runs.operation_resolution import UNCERTAIN_SIDE_EFFECT, operations_resolved
from packages.runs.operations import OperationLedger
from packages.runs.redaction import redact_value
from packages.runs.store import FencedOut, RunStore
from packages.runs.task_binding import walk
from packages.runs.tree import cancel_tree, settle_descendants

log = logging.getLogger("qwen-proxy")

ACTOR = "system:composition-worker"
DISPATCH_KIND = "composition"
_IN_FLIGHT = (RunState.STARTING, RunState.RUNNING, RunState.VERIFYING, RunState.RECOVERING)
_SCAN = (RunState.QUEUED, RunState.RETRYING, RunState.WAITING_FOR_APPROVAL) + _IN_FLIGHT
_SCAN_LIMIT = 200
_SCAN_PAGES = 25  # 5,000 rows per state per tick at most

WorkflowFactory = Callable[[RunStore, dict[str, Any]], tuple[CompositionSpec, ChildExecutor]]
_REGISTRY: dict[str, tuple[str, WorkflowFactory]] = {}


@dataclass(frozen=True)
class HeldLease:
    """The lease the current composition pass runs under, for steps with side effects.

    A step must fence a side effect with THIS token, never with the token it reads off
    the run record: after a takeover the record holds the new owner's token, and a stale
    worker reading it would pass the fence it is meant to fail.
    """

    run_id: str
    token: int
    lease: RunLease
    holder: str
    clock: Callable[[], float] = time.time

    async def remaining_s(self) -> float:
        """Seconds left on the lease (0 when another holder took it)."""
        doc = await self.lease.current(run_lease_key(self.run_id))
        if not doc or doc.get("holder") != self.holder or doc.get("token") != self.token:
            return 0.0
        return remaining_s(doc, self.clock())


_CURRENT: contextvars.ContextVar[HeldLease | None] = contextvars.ContextVar(
    "composition_lease", default=None)


def current_lease() -> HeldLease | None:
    """The lease of the composition pass this coroutine belongs to, if any."""
    return _CURRENT.get()


def register_workflow(name: str, factory: WorkflowFactory, *, version: str = "1") -> None:
    """Make workflow *name* runnable by every worker in this process."""
    _REGISTRY[name] = (version, factory)
    workflow_identity.remember(name, version, factory)


def registered_workflows() -> dict[str, str]:
    """Workflow name -> version."""
    return {name: version for name, (version, _) in _REGISTRY.items()}


def default_worker_id() -> str:
    """``host:pid:random``; unique per process start, stable for its lifetime."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


@dataclass
class TickReport:
    """What one ``tick`` did, for logs, tests and the dashboard."""

    ran: list[str] = field(default_factory=list)
    recovered: list[str] = field(default_factory=list)
    dead_lettered: list[str] = field(default_factory=list)
    parked: list[str] = field(default_factory=list)
    lost_lease: list[str] = field(default_factory=list)
    outcomes: dict[str, str] = field(default_factory=dict)


class CompositionWorker:
    """Claims runnable composition roots from a shared ``RunStore`` and runs them."""

    def __init__(self, store: RunStore, *, lease: RunLease | None = None,
                 worker_id: str | None = None, ttl_s: float | None = None,
                 renew_s: float | None = None, clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.lease = lease if lease is not None else RunLease(store._db)
        self.worker_id = worker_id or default_worker_id()
        self._ttl = float(ttl_s if ttl_s is not None else runs_settings.lease_ttl_s())
        self._renew = float(renew_s if renew_s is not None else runs_settings.lease_renew_s())
        self._clock = clock
        self.paused = False
        self.draining = False
        self.drained = False  # set when a drain finished: run_forever then returns
        self.fleet = WorkerFleet(store)
        self._started = time.time()  # presence is wall clock: other processes read it
        self._state = "active"
        self._scan_from: dict[str, int] = {}  # per-state scan cursor across ticks
        self._current: str | None = None

    # ── submission ──────────────────────────────────────────────────────────

    async def submit(self, workflow: str, payload: dict[str, Any] | None = None, *,
                     company_id: str | None = None, owner_id: str | None = None,
                     idempotency_key: str | None = None) -> RunRecord:
        """Create the root run of *workflow* (queued). Same idempotency key, same run."""
        version, factory = _lookup(workflow)
        data = redact_value(dict(payload or {}))
        spec, _ = factory(self.store, data)
        dispatch = {"kind": DISPATCH_KIND, "workflow": workflow, "input": data}
        deadline = self._clock() + spec.deadline_s if spec.deadline_s else None
        # One company for the run and its idempotency scope: a factory's company must not
        # be replaced by the "_" scope, or two companies' runs would share one key.
        company = company_id or spec.company_id

        def make() -> RunRecord:
            return RunRecord(company_id=company, owner_id=owner_id,
                             initiated_by=ACTOR, workflow_id=spec.name, workflow_version=version,
                             budget=dict(spec.budget), deadline_at=deadline,
                             state=RunState.QUEUED, dispatch=dispatch)

        if idempotency_key:
            run, created = await self.store.get_or_create(company or "_", idempotency_key, make)
        else:
            run, created = await self.store.create(make()), True
        if created:
            await self.store.append_event(run.run_id, "composition_created", {
                "name": spec.name, "workflow": workflow, "steps": len(spec.steps)}, actor=ACTOR)
        return run

    # ── the loop ────────────────────────────────────────────────────────────

    async def run_forever(self, stop: asyncio.Event, *, poll_s: float = 1.0) -> None:
        """Tick until *stop* is set. A failing tick is logged, never fatal."""
        while not stop.is_set() and not self.drained:
            try:
                await self.tick()
            except Exception:
                log.exception("composition worker %s: tick failed", self.worker_id)
            try:
                await asyncio.wait_for(stop.wait(), timeout=poll_s)
            except asyncio.TimeoutError:
                pass

    async def tick(self) -> TickReport:
        """Claim and run every root that is runnable now, one at a time."""
        report = TickReport()
        if not await self._may_claim():
            return report
        for run in await self._candidates():
            if not await self._may_claim():
                break
            why = await self.runnable(run)
            if why is None:
                continue
            held = await self.lease.current(run_lease_key(run.run_id)) or {}
            previous = held.get("holder") or run.lease_owner  # the lease is authoritative
            token = await self._claim(run)
            if token is None:
                continue
            self._current = run.run_id
            try:
                await self._beat()
                await self._process(run.run_id, token, why, report, previous_owner=previous)
            finally:
                self._current = None
                await self._beat()
        return report

    async def _may_claim(self) -> bool:
        """Apply the fleet switch, the kill switch and local pause; record presence."""
        await sync_platform_controls()
        directive = await self.fleet.directive(self.worker_id)
        draining = self.draining or directive == "drain"
        paused = self.paused or directive == "pause" or kill_switch_engaged()
        state = "draining" if draining else "paused" if paused else "active"
        if draining and self._current is None:
            self.drained, state = True, "drained"
        self._state = state
        await self.fleet.beat(self.worker_id, state, self._current, self._started)
        return not (draining or paused)

    async def _beat(self) -> None:
        """Publish presence now (claimed run, state). Never raises."""
        try:
            await self.fleet.beat(self.worker_id, self._state, self._current, self._started)
        except Exception:
            log.warning("composition worker %s: presence beat failed", self.worker_id,
                        exc_info=True)

    async def _keep_in_sync(self) -> None:
        """While a pass runs: re-apply dashboard controls and refresh presence.

        Every ``fleet.SYNC_EVERY_S``, independent of the lease heartbeat (whose default
        interval is longer), so a kill switch or privacy change reaches a busy worker.
        """
        while True:
            await asyncio.sleep(SYNC_EVERY_S)
            await sync_platform_controls()
            await self._beat()

    async def _candidates(self) -> list[RunRecord]:
        """Composition roots worth checking, oldest first.

        Each state is read at most ``_SCAN_PAGES`` pages per tick, from a cursor that
        advances across ticks and wraps at the end. Work per tick stays bounded, and
        every record is inspected within a bounded number of ticks however many newer
        roots are parked ahead of it.
        """
        runs: list[RunRecord] = []
        for state in _SCAN:
            start = self._scan_from.get(state.value, 0)
            skip = start
            for _ in range(_SCAN_PAGES):
                rows = await self.store.list(state=state, limit=_SCAN_LIMIT, skip=skip)
                runs.extend(r for r in rows if isinstance(r.dispatch, dict)
                            and r.dispatch.get("kind") == DISPATCH_KIND)
                skip += len(rows)
                if len(rows) < _SCAN_LIMIT:  # reached the end: next tick starts over
                    skip = 0
                    if start == 0:
                        break
                    start = 0
            self._scan_from[state.value] = skip
        unique = {r.run_id: r for r in runs}
        return sorted(unique.values(), key=lambda r: r.created_at)

    async def runnable(self, run: RunRecord) -> str | None:
        """Why *run* may be claimed now (queued, retry_due, approval_decided, abandoned), else None."""
        now = self._clock()
        if run.is_terminal:
            return None
        live = remaining_s(await self.lease.current(run_lease_key(run.run_id)), now) > 0
        if run.cancel_requested and not live:
            return "cancel"
        if run.deadline_at is not None and run.deadline_at <= now and not live:
            return "deadline"
        if run.cancel_requested:
            return None
        if run.state is RunState.QUEUED and (run.not_before is None or run.not_before <= now):
            return "queued"
        if run.state is RunState.RETRYING:
            return "retry_due" if run.not_before is None or run.not_before <= now else None
        if run.state is RunState.WAITING_FOR_APPROVAL \
                and run.waiting_reason == UNCERTAIN_SIDE_EFFECT:
            # Parked by recovery: it resumes once a person resolved every open operation.
            return "approval_decided" if await operations_resolved(self.store, run.run_id) \
                else None
        if run.state is RunState.WAITING_FOR_APPROVAL:
            return "approval_decided" if await composition_approvals.decided(self.store, run) \
                else None
        if run.state is RunState.RECOVERING and run.not_before is not None \
                and run.not_before > now:
            return None  # recovery waits for an operation's deadline before reconciling again
        if run.state in _IN_FLIGHT:
            # Taking over a dead worker's run obeys the same switch as task bound runs.
            return None if live or not runs_settings.runs_recovery_enabled() else "abandoned"
        return None

    async def _claim(self, run: RunRecord) -> int | None:
        """Take the run lease and install its token on the record; None if someone else won."""
        key = run_lease_key(run.run_id)
        token = await self.lease.acquire(key, self.worker_id, self._ttl, run.run_id,
                                         now=self._clock())
        if token is None:
            return None
        # The token only moves forward: a claimant that stalled after acquiring an older
        # lease can never overwrite a newer holder's token (storage enforced).
        fenced = await self.store.update(run.run_id, {
            "lease_token": token, "lease_owner": self.worker_id, "heartbeat_at": self._clock()},
            expect={"state": run.state.value},
            any_of=[{"lease_token": None},  # nosec B105 — a fencing-token field, not a password
                    {"lease_token": ("lt", token)}])
        if not fenced:  # the state moved between the scan and the claim
            await self.lease.release(key, self.worker_id, token)
            return None
        if not await self._still_due(run.run_id):
            # Another worker ran it after this scan and set a later retry time.
            await self.lease.release(key, self.worker_id, token)
            return None
        await self.store.append_event(run.run_id, "worker_claimed", {
            "worker": self.worker_id, "token": token, "from_state": run.state.value}, actor=ACTOR)
        return token

    async def _still_due(self, run_id: str) -> bool:
        """Re-read under the lease: a queued or retrying root must not be early.

        A cancel or a passed deadline is never held back by a retry time.
        """
        run = await self.store.get(run_id)
        if run is None:
            return False
        now = self._clock()
        if run.cancel_requested or (run.deadline_at is not None and run.deadline_at <= now):
            return True
        if run.state in (RunState.QUEUED, RunState.RETRYING, RunState.RECOVERING) \
                and run.not_before is not None:
            return run.not_before <= now
        return True

    # ── one pass over one root ──────────────────────────────────────────────

    async def _process(self, run_id: str, token: int, why: str, report: TickReport, *,
                       previous_owner: str | None = None) -> None:
        key = run_lease_key(run_id)
        try:
            if why in ("cancel", "deadline"):
                report.outcomes[run_id] = await self._stop(run_id, token, why)
                return
            if why == "abandoned" and not await self._recover(run_id, token, report,
                                                              previous_owner):
                return
            outcome = await self._execute(run_id, token, report)
            if outcome is not None:
                report.ran.append(run_id)
                report.outcomes[run_id] = outcome
        except FencedOut:
            log.warning("composition worker %s: fenced out of run %s", self.worker_id, run_id)
            report.lost_lease.append(run_id)
        finally:
            await self.store.update(run_id, {"lease_owner": None}, token=token)
            await self.lease.release(key, self.worker_id, token)

    async def _stop(self, run_id: str, token: int, why: str) -> str:
        """Settle a resting root that was cancelled or passed its deadline, children first."""
        target = RunState.CANCELLED if why == "cancel" else RunState.TIMED_OUT
        reason = "cancelled by operator" if why == "cancel" else "deadline passed"
        await cancel_tree(self.store, run_id, reason=reason, actor=ACTOR, include_self=False)
        await self._settle_orphans(run_id, token, reason)
        await walk(self.store, run_id, target, token=token, reason=reason, actor=ACTOR)
        return target.value

    async def _settle_orphans(self, run_id: str, token: int, reason: str) -> None:
        """Settle every unfinished descendant before the root becomes terminal.

        Children run inside the composer that held the root's lease. This worker holds it
        now, so a child still ``running`` has no executor left and nothing else would ever
        settle it. The former holder is fenced out of each unfinished child first (the
        composer's own takeover stamp), so it cannot commit a result afterwards; finished
        children are kept as they are.
        """
        for child in await self.store.list(parent_run_id=run_id, limit=1000):
            if not child.is_terminal:
                await self.store.update(child.run_id, {"result_fence": token}, any_of=[
                    {"result_fence": None}, {"result_fence": ("lt", token)},
                    {"result_fence": token}])
        if not await self.store.update(run_id, {}, token=token):
            raise FencedOut(f"run {run_id}: lease token {token} is no longer current")
        await settle_descendants(self.store, run_id, reason=reason, actor=ACTOR)

    async def _recover(self, run_id: str, token: int, report: TickReport,
                       previous: str | None) -> bool:
        """Take over a root whose worker died. False when it was parked or dead lettered."""
        run = await self.store.get(run_id)
        if run is None:
            return False
        await walk(self.store, run_id, RunState.RECOVERING, token=token,
                   reason="lease_expired", actor=ACTOR)
        reconciled = await OperationLedger(self.store).reconcile_run(run_id, now=self._clock())
        history = [*run.recovery_history, {"at": self._clock(), "from_worker": previous,
                                           "by_worker": self.worker_id, "attempt": run.attempt}]
        if reconciled.recheck_at is not None:
            return await self._defer_recovery(run_id, token, history, reconciled.recheck_at)
        if reconciled.must_park:
            await self.store.update(run_id, {"recovery_history": history}, token=token)
            await walk(self.store, run_id, RunState.WAITING_FOR_APPROVAL, token=token,
                       reason="uncertain_side_effect", actor=ACTOR)
            report.parked.append(run_id)
            return False
        if run.attempt >= runs_settings.max_attempts():
            await self._settle_orphans(run_id, token, f"recovered {run.attempt} times")
            await walk(self.store, run_id, RunState.FAILED, token=token,
                       reason=f"recovered {run.attempt} times", actor=ACTOR)
            await walk(self.store, run_id, RunState.DEAD_LETTER, token=token, actor=ACTOR)
            report.dead_lettered.append(run_id)
            return False
        await self.store.update(run_id, {"attempt": run.attempt + 1,
                                         "recovery_history": history}, token=token)
        await self.store.append_event(run_id, "run_recovered", {
            "from_worker": previous, "by_worker": self.worker_id, "attempt": run.attempt + 1,
            "operations": [o.outcome for o in reconciled.outcomes]}, actor=ACTOR)
        await walk(self.store, run_id, RunState.QUEUED, token=token, reason="recovered", actor=ACTOR)
        report.recovered.append(run_id)
        # The worker stopped after writing a retry time but before the root became
        # RETRYING: leave it queued until then (the queued path honours not_before).
        return run.not_before is None or run.not_before <= self._clock()

    async def _defer_recovery(self, run_id: str, token: int, history: list[dict[str, Any]],
                              recheck_at: float) -> bool:
        """Stay ``recovering`` until an operation's deadline, then reconcile it again.

        Before the deadline the former holder may still be inside the call, so neither
        outcome can be known; after it the tool's reconciler can decide. Only a
        reconciler's ``unknown`` parks the run for a person. Always returns False.
        """
        await self.store.update(run_id, {"recovery_history": history, "not_before": recheck_at},
                                token=token)
        await self.store.append_event(run_id, "recovery_deferred", {
            "until": recheck_at, "by_worker": self.worker_id}, actor=ACTOR)
        return False

    async def _execute(self, run_id: str, token: int, report: TickReport) -> str | None:
        """Run the composition under a renewed lease; the state it rested in, or None if lost."""
        run = await self.store.get(run_id)
        if run is None or not isinstance(run.dispatch, dict):
            return None
        try:
            _, factory = _lookup(str(run.dispatch.get("workflow")))
        except KeyError:
            await walk(self.store, run_id, RunState.FAILED, token=token,
                       reason="workflow not registered on this worker", actor=ACTOR)
            return RunState.FAILED.value
        spec, executor = factory(self.store, dict(run.dispatch.get("input") or {}))
        heartbeat = self._heartbeat(run_id, token)
        bound = _CURRENT.set(HeldLease(run_id, token, self.lease, self.worker_id, self._clock))
        try:  # the task copies the context now, so every step sees this lease
            work = asyncio.create_task(
                Composer(self.store, executor, fence_token=token, clock=self._clock,
                         bound_approvals=True).run(run_id, spec))
        finally:
            _CURRENT.reset(bound)
        lost = asyncio.create_task(heartbeat.lost.wait())
        sync = asyncio.create_task(self._keep_in_sync())
        stopped_early = False
        try:
            await asyncio.wait({work, lost}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            # Also on cancellation (shutdown): the composer is stopped and awaited
            # before the caller releases the lease, so no executor outlives ownership.
            if not work.done():
                stopped_early = True
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
            sync.cancel()
            lost.cancel()
            await asyncio.gather(sync, lost, return_exceptions=True)
            await heartbeat.stop()
        if stopped_early:
            await self.store.append_event(run_id, "worker_lost_lease", {
                "worker": self.worker_id, "token": token}, actor=ACTOR)
            report.lost_lease.append(run_id)
            return None
        return await self._after(run_id, token, work.result())

    def _heartbeat(self, run_id: str, token: int) -> LeaseHeartbeat:
        hb = LeaseHeartbeat(self.lease, run_lease_key(run_id), self.worker_id, token,
                            ttl_s=self._ttl, renew_s=self._renew)

        async def beat() -> None:
            await self.store.update(run_id, {"heartbeat_at": self._clock()}, token=token)
            await save_checkpoint(self.store, run_id, token)

        hb.on_tick = beat
        hb.start()
        return hb

    async def _after(self, run_id: str, token: int, result: CompositionResult) -> str:
        """Record why a root that rests (not finished) is waiting, and when it may run again."""
        await save_checkpoint(self.store, run_id, token)
        if result.state == RunState.WAITING_FOR_APPROVAL.value:
            step = composition_approvals.waiting_step(await self.store.get(run_id))
            if step:
                await composition_approvals.ensure_requested(self.store, run_id, step)
        if result.state == RunState.RETRYING.value:
            run = await self.store.get(run_id)
            usage = dict(run.usage) if run else {}
            waits = int(usage.get("provider_waits") or 0) + 1
            usage["provider_waits"] = waits
            # Never sooner than the longest wait a step asked for in this pass
            # (RetryLater.retry_after_s); deferrals of earlier passes are ignored.
            asked = 0.0
            for e in await self.store.recent_events(run_id):
                if e.kind == "waiting_for_provider":
                    asked = 0.0
                elif e.kind == "step_deferred":
                    asked = max(asked, float(e.data.get("retry_after_s") or 0))
            backoff = max(_provider_backoff(waits), asked)
            # The composer already stored the step's own retry time; the event window above
            # can miss it (many later events), so never move it earlier.
            not_before = max(self._clock() + backoff, float(run.not_before or 0) if run else 0.0)
            await self.store.update(run_id, {"not_before": not_before, "usage": usage,
                                             "waiting_reason": "waiting_for_provider"}, token=token)
            await self.store.append_event(run_id, "waiting_for_provider", {
                "retry_in_s": round(backoff, 1)}, actor=ACTOR)
        return result.state


def _lookup(workflow: str) -> tuple[str, WorkflowFactory]:
    if workflow not in _REGISTRY:
        raise KeyError(f"workflow {workflow!r} is not registered")
    return _REGISTRY[workflow]


def _provider_backoff(waits: int) -> float:
    """Bounded backoff for a root waiting on a model provider: base x 2^(n-1), at most 15 min."""
    base = max(runs_settings.retry_backoff_base_s(), 1)
    return float(min(base * (2 ** min(max(waits - 1, 0), 10)), 900))


async def build_checkpoint(store: RunStore, run_id: str) -> dict[str, Any]:
    """A bounded resume summary of a composition, built from its records (no transcript).

    Goal, plan, finished and pending steps with references to their child runs, pending
    approval, artifacts and retry history. The child run records stay the source of
    truth for results; this is what an operator (or a fresh worker) reads first.
    """
    run = await store.get(run_id)
    if run is None:
        return {}
    children = await store.list(parent_run_id=run_id, limit=500)
    done = {c.phase: c.run_id for c in children if c.state is RunState.SUCCEEDED}
    open_ = {c.phase: c.state.value for c in children if not c.is_terminal}
    failed = {c.phase: c.failure_reason for c in children
              if c.is_terminal and c.state is not RunState.SUCCEEDED}
    return {
        "run_id": run_id, "workflow": run.workflow_id, "version": run.workflow_version,
        "goal": (run.dispatch or {}).get("workflow"), "state": run.state.value,
        "attempt": run.attempt, "completed_steps": done, "in_progress": open_,
        "failed_steps": failed, "pending_approval": run.waiting_reason
        if run.state is RunState.WAITING_FOR_APPROVAL else None,
        "artifact_refs": list(run.artifact_refs), "requested_model": run.requested_model,
        "resolved_model": run.resolved_model, "recovery_history": run.recovery_history[-10:],
        "saved_at": time.time(),
    }


async def save_checkpoint(store: RunStore, run_id: str, token: int) -> bool:
    """Persist the summary and point ``checkpoint_ref`` at it (only while fenced). Never raises."""
    from packages.runs import checkpoints

    try:
        body = await build_checkpoint(store, run_id)
        if not body or not await store.update(run_id, {"checkpoint_ref": f"run_checkpoints/{run_id}"},
                                              token=token):
            return False
        return await checkpoints.save(body, session_id=run_id, run_id=run_id, store=store)
    except Exception:
        log.warning("composition worker: checkpoint of %s failed", run_id, exc_info=True)
        return False
