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
import logging
import os
import socket
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from packages.config import runs_settings
from packages.runs.composer import Composer
from packages.runs.composition import ChildExecutor, CompositionResult, CompositionSpec
from packages.runs.lease import LeaseHeartbeat, RunLease, remaining_s, run_lease_key
from packages.runs.models import RunRecord, RunState
from packages.runs.operations import OperationLedger
from packages.runs.redaction import redact_value
from packages.runs.store import FencedOut, RunStore
from packages.runs.task_binding import walk
from packages.runs.tree import cancel_tree

log = logging.getLogger("qwen-proxy")

ACTOR = "system:composition-worker"
DISPATCH_KIND = "composition"
_IN_FLIGHT = (RunState.STARTING, RunState.RUNNING, RunState.VERIFYING, RunState.RECOVERING)
_SCAN = (RunState.QUEUED, RunState.RETRYING, RunState.WAITING_FOR_APPROVAL) + _IN_FLIGHT
_SCAN_LIMIT = 200

WorkflowFactory = Callable[[RunStore, dict[str, Any]], tuple[CompositionSpec, ChildExecutor]]
_REGISTRY: dict[str, tuple[str, WorkflowFactory]] = {}


def register_workflow(name: str, factory: WorkflowFactory, *, version: str = "1") -> None:
    """Make workflow *name* runnable by every worker in this process."""
    _REGISTRY[name] = (version, factory)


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

        def make() -> RunRecord:
            return RunRecord(company_id=company_id or spec.company_id, owner_id=owner_id,
                             initiated_by=ACTOR, workflow_id=spec.name, workflow_version=version,
                             budget=dict(spec.budget), deadline_at=deadline,
                             state=RunState.QUEUED, dispatch=dispatch)

        if idempotency_key:
            run, created = await self.store.get_or_create(company_id or "_", idempotency_key, make)
        else:
            run, created = await self.store.create(make()), True
        if created:
            await self.store.append_event(run.run_id, "composition_created", {
                "name": spec.name, "workflow": workflow, "steps": len(spec.steps)}, actor=ACTOR)
        return run

    # ── the loop ────────────────────────────────────────────────────────────

    async def run_forever(self, stop: asyncio.Event, *, poll_s: float = 1.0) -> None:
        """Tick until *stop* is set. A failing tick is logged, never fatal."""
        while not stop.is_set():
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
        if self.paused or self.draining:
            return report
        for run in await self._candidates():
            why = await self.runnable(run)
            if why is None:
                continue
            held = await self.lease.current(run_lease_key(run.run_id)) or {}
            previous = held.get("holder") or run.lease_owner  # the lease is authoritative
            token = await self._claim(run)
            if token is None:
                continue
            await self._process(run.run_id, token, why, report, previous_owner=previous)
        return report

    async def _candidates(self) -> list[RunRecord]:
        runs: list[RunRecord] = []
        for state in _SCAN:
            for run in await self.store.list(state=state, limit=_SCAN_LIMIT):
                if isinstance(run.dispatch, dict) and run.dispatch.get("kind") == DISPATCH_KIND:
                    runs.append(run)
        runs.sort(key=lambda r: r.created_at)
        return runs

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
        if run.state is RunState.WAITING_FOR_APPROVAL:
            return "approval_decided" if await self._decision_recorded(run) else None
        if run.state in _IN_FLIGHT:
            return None if live else "abandoned"
        return None

    async def _decision_recorded(self, run: RunRecord) -> bool:
        step = (run.waiting_reason or "").removeprefix("approval:")
        if not step:
            return False
        events = await self.store.list_events(run.run_id, limit=1000)
        return any(e.kind in ("approval_granted", "approval_denied") and e.data.get("step") == step
                   for e in events)

    async def _claim(self, run: RunRecord) -> int | None:
        """Take the run lease and install its token on the record; None if someone else won."""
        key = run_lease_key(run.run_id)
        token = await self.lease.acquire(key, self.worker_id, self._ttl, run.run_id,
                                         now=self._clock())
        if token is None:
            return None
        fenced = await self.store.update(run.run_id, {
            "lease_token": token, "lease_owner": self.worker_id, "heartbeat_at": self._clock()},
            expect={"state": run.state.value})
        if not fenced:  # the state moved between the scan and the claim
            await self.lease.release(key, self.worker_id, token)
            return None
        await self.store.append_event(run.run_id, "worker_claimed", {
            "worker": self.worker_id, "token": token, "from_state": run.state.value}, actor=ACTOR)
        return token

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
        await walk(self.store, run_id, target, token=token, reason=reason, actor=ACTOR)
        return target.value

    async def _recover(self, run_id: str, token: int, report: TickReport,
                       previous: str | None) -> bool:
        """Take over a root whose worker died. False when it was parked or dead lettered."""
        run = await self.store.get(run_id)
        if run is None:
            return False
        await walk(self.store, run_id, RunState.RECOVERING, token=token,
                   reason="lease_expired", actor=ACTOR)
        reconciled = await OperationLedger(self.store).reconcile_run(run_id)
        history = [*run.recovery_history, {"at": self._clock(), "from_worker": previous,
                                           "by_worker": self.worker_id, "attempt": run.attempt}]
        if reconciled.must_park:
            await self.store.update(run_id, {"recovery_history": history}, token=token)
            await walk(self.store, run_id, RunState.WAITING_FOR_APPROVAL, token=token,
                       reason="uncertain_side_effect", actor=ACTOR)
            report.parked.append(run_id)
            return False
        if run.attempt >= runs_settings.max_attempts():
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
        return True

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
        work = asyncio.create_task(Composer(self.store, executor, fence_token=token).run(run_id, spec))
        lost = asyncio.create_task(heartbeat.lost.wait())
        try:
            await asyncio.wait({work, lost}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            await heartbeat.stop()
            lost.cancel()
        if not work.done():
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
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

        hb.on_tick = beat
        hb.start()
        return hb

    async def _after(self, run_id: str, token: int, result: CompositionResult) -> str:
        """Record why a root that rests (not finished) is waiting, and when it may run again."""
        if result.state == RunState.RETRYING.value:
            run = await self.store.get(run_id)
            usage = dict(run.usage) if run else {}
            waits = int(usage.get("provider_waits") or 0) + 1
            usage["provider_waits"] = waits
            backoff = _provider_backoff(waits)
            await self.store.update(run_id, {"not_before": self._clock() + backoff, "usage": usage,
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
