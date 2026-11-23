"""CodeRabbit review findings on the durable orchestrator queue (PR 2017)."""
from __future__ import annotations

import asyncio
import time
from typing import Callable

import pytest

from packages.config import control_overrides
from packages.runs.lease import RunLease, run_lease_key
from packages.runs.models import RunRecord, RunState
from packages.runs.store import RunStore
from services import orchestrator_queue as oq
from services import orchestrator_queue_durable as durable
from services.orchestrator_queue import OrchestratorQueue
from services.orchestrator_queue_durable import ACTOR, DurableLedger, RecordOutcome

KIND = "review_kind"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_QUEUE_DURABLE", "true")  # durability is opt in; these tests cover it on
    # Pin the live flag: a control override leaked by another test must not flip it.
    monkeypatch.setattr(oq.runs_settings, "orchestrator_queue_durable", lambda: True)
    monkeypatch.setattr(durable, "_REGISTRY", {})
    yield
    control_overrides.apply_overrides({})


def _queue(store: RunStore, lease: RunLease) -> OrchestratorQueue:
    return OrchestratorQueue(max_concurrent=2, store=store, lease=lease)


async def _until(cond: Callable[[], bool], timeout: float = 5.0) -> bool:
    """Poll *cond* (bounded) instead of sleeping a fixed time."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if cond():
            return True
        await asyncio.sleep(0.01)
    return cond()


async def _seed(store: RunStore, run_id: str, state: RunState, token: int | None, **extra) -> None:
    await store.create(RunRecord(
        run_id=run_id, workflow_id=run_id, state=state, initiated_by=ACTOR, lease_token=token,
        dispatch={"kind": KIND, "payload": {}}, **extra))


# ── finding 1: the lease token install is fenced ────────────────────────────────

@pytest.mark.parametrize("state", [RunState.QUEUED, RunState.FAILED])
async def test_record_does_not_lower_a_newer_stored_token(state):
    store, lease = RunStore(), RunLease()
    await _seed(store, "r1", state, 9)
    ledger = DurableLedger(store, lease, holder="stale")
    outcome = await ledger.record("r1", (KIND, {}))
    assert outcome is RecordOutcome.HELD_ELSEWHERE
    rec = await store.get("r1")
    assert rec.lease_token == 9 and rec.state is state
    assert "r1" not in ledger._tokens


async def test_claim_does_not_lower_a_newer_stored_token():
    store, lease = RunStore(), RunLease()
    await _seed(store, "r2", RunState.QUEUED, 9)
    ledger = DurableLedger(store, lease, holder="stale")
    durable.register_job_kind(KIND, lambda p, rid: (asyncio.sleep, (0,), {}))
    assert await ledger.reconcile() == []
    assert (await store.get("r2")).lease_token == 9
    assert "r2" not in ledger._tokens
    assert (await lease.current(run_lease_key("r2")) or {}).get("holder") != "stale"


async def test_first_claim_and_newer_takeover_still_install_the_token():
    store, lease = RunStore(), RunLease()
    await _seed(store, "r3", RunState.QUEUED, None)
    durable.register_job_kind(KIND, lambda p, rid: (asyncio.sleep, (0,), {}))
    ledger = DurableLedger(store, lease, holder="first")
    assert [c.run_id for c in await ledger.reconcile()] == ["r3"]
    token = (await store.get("r3")).lease_token
    assert token == 1
    await ledger.release_all()
    other = DurableLedger(store, lease, holder="second")
    assert [c.run_id for c in await other.reconcile()] == ["r3"]
    assert (await store.get("r3")).lease_token == 2


# ── finding 3: reconcile scans queue-owned records, not the newest 200 of all ────

async def test_reconcile_finds_an_old_queue_record_behind_many_foreign_ones():
    store, lease = RunStore(), RunLease()
    durable.register_job_kind(KIND, lambda p, rid: (asyncio.sleep, (0,), {}))
    await _seed(store, "old-queue-run", RunState.QUEUED, None, created_at=1.0)
    for i in range(durable._SCAN_LIMIT + 5):
        await store.create(RunRecord(run_id=f"other-{i}", workflow_id=f"other-{i}",
                                     state=RunState.QUEUED, initiated_by="system:dispatcher"))
    ledger = DurableLedger(store, lease, holder="h")
    assert [c.run_id for c in await ledger.reconcile()] == ["old-queue-run"]


# ── finding 5: reconcile reserves the run_id before its first await ─────────────

async def test_enqueue_during_reconcile_claim_does_not_double_queue():
    store, lease = RunStore(), RunLease()
    durable.register_job_kind(KIND, lambda p, rid: (asyncio.sleep, (0,), {}))
    await _seed(store, "dup", RunState.QUEUED, None)
    q = _queue(store, lease)
    reached, gate = asyncio.Event(), asyncio.Event()
    real_acquire = lease.acquire

    async def slow_acquire(*a, **kw):
        reached.set()
        await gate.wait()
        return await real_acquire(*a, **kw)

    lease.acquire = slow_acquire
    rec_task = asyncio.create_task(q.reconcile())
    await asyncio.wait_for(reached.wait(), 5)
    enq = asyncio.create_task(q.enqueue("dup", asyncio.sleep, 0, durable_job=(KIND, {})))
    await asyncio.sleep(0)  # let enqueue run up to its first await
    gate.set()
    assert await rec_task == ["dup"]
    assert await enq is False
    assert [e.run_id for e in q._queue] == ["dup"]


async def _take_over(store: RunStore, lease: RunLease, run_id: str, holder: str) -> int:
    """Another process takes the (expired) lease and installs its newer fence."""
    token = await lease.acquire(run_lease_key(run_id), holder, 60.0, run_id, now=time.time() + 10_000)
    assert token is not None
    assert await store.update(run_id, {"lease_token": token})
    return token


# ── finding 4: the job must not run without a durable start ─────────────────────

async def test_job_does_not_run_when_the_durable_start_is_fenced_out():
    store, lease = RunStore(), RunLease()
    calls: list[str] = []

    async def job() -> None:
        calls.append("ran")

    q = _queue(store, lease)
    assert await q.enqueue("fenced", job, durable_job=(KIND, {})) is True
    await _take_over(store, lease, "fenced", "other-process")
    await q.start()
    try:
        assert await _until(lambda: q.queue_depth == 0 and q.active_count == 0)
        assert calls == []
        assert "fenced" not in q.ledger._tokens
        assert "fenced" not in q._claimed
    finally:
        await q.stop()


async def test_transient_start_failure_leaves_the_entry_recoverable(monkeypatch):
    store, lease = RunStore(), RunLease()
    calls: list[str] = []

    async def job() -> None:
        calls.append("ran")

    durable.register_job_kind(KIND, lambda p, rid: (job, (), {}))
    q = _queue(store, lease)
    assert await q.enqueue("flaky", job, durable_job=(KIND, {})) is True
    real = store.transition

    async def broken(*a, **kw):
        raise ConnectionError("store down")

    monkeypatch.setattr(store, "transition", broken)
    await q.start()
    try:
        assert await _until(lambda: q.queue_depth == 0 and q.active_count == 0)
        assert calls == []
        monkeypatch.setattr(store, "transition", real)
        assert "flaky" not in q.ledger._tokens and "flaky" not in q._claimed
        assert (await store.get("flaky")).state is RunState.QUEUED
        assert [c.run_id for c in await q.ledger.reconcile(skip=q._claimed)] == ["flaky"]
    finally:
        await q.stop()


# ── finding 2: a failed completion write must not free the lease of a finished run ──

async def test_failed_completion_write_keeps_the_lease_and_is_retried(monkeypatch):
    store, lease = RunStore(), RunLease()
    calls: list[str] = []

    async def job() -> str:
        calls.append("ran")
        return "ok"

    durable.register_job_kind(KIND, lambda p, rid: (job, (), {}))
    monkeypatch.setattr(durable, "_SETTLE_BACKOFF_S", 0.0, raising=False)
    q = _queue(store, lease)
    assert await q.enqueue("done-run", job, durable_job=(KIND, {})) is True
    real = store.transition
    state = {"down": True}

    async def flaky(run_id, to_state, **kw):
        if state["down"] and to_state not in (RunState.STARTING, RunState.RUNNING):
            raise ConnectionError("store down")
        return await real(run_id, to_state, **kw)

    monkeypatch.setattr(store, "transition", flaky)
    await q.start()
    try:
        assert await _until(lambda: calls == ["ran"] and q.active_count == 0)
        # still leased, so no other process can re-dispatch the finished job
        assert await lease.acquire(run_lease_key("done-run"), "other", 60.0, "done-run") is None
        assert (await store.get("done-run")).state is RunState.RUNNING
        state["down"] = False
        await q.ledger.renew_all()
        assert (await store.get("done-run")).state is RunState.SUCCEEDED
        assert "done-run" not in q.ledger._tokens
        assert (await lease.current(run_lease_key("done-run")))["holder"] == ""
        assert calls == ["ran"]
    finally:
        await q.stop()


# ── finding 7: a recovered workflow_execute resumes its run, it does not start a new one ──

class _FakeCheckpoints:
    def __init__(self, docs): self.docs = docs
    async def save(self, run): pass
    async def restore_in_flight_runs(self): return self.docs


def _orchestrator(monkeypatch, docs):
    from services import workflow_orchestrator as wfo
    monkeypatch.setattr("packages.config.autonomy_limits.kill_switch_engaged", lambda: True)
    orch = wfo.WorkflowOrchestrator()
    orch._checkpoint_store = _FakeCheckpoints(docs)
    monkeypatch.setattr(wfo, "get_workflow_orchestrator", lambda: orch)
    return orch


async def _recover(payload_request: str, run_id: str):
    from services import orchestrator_supervisor as sv
    fn, args, kwargs = sv._rebuild_workflow_execute({"request": payload_request}, run_id)
    return await fn(*args, **kwargs)


async def test_recovered_workflow_execute_reuses_the_original_run_id(monkeypatch):
    from services import orchestrator_supervisor as sv
    orch = _orchestrator(monkeypatch, [])  # not in memory, no checkpoint
    with pytest.raises(sv.WorkflowRunFailed):  # the kill switch is on: the run is refused, under its own id
        await _recover("do it", "wfo_original")
    assert orch._runs["wfo_original"].run_id == "wfo_original"
    assert list(orch._runs) == ["wfo_original"]


async def test_recovered_workflow_execute_loads_the_checkpointed_run(monkeypatch):
    doc = {"run_id": "wfo_ckpt", "snapshot": {"status": "running", "user_id": "u1",
                                              "retry_count": 2, "_request": {"request": "do it"}}}
    from services import orchestrator_supervisor as sv
    orch = _orchestrator(monkeypatch, [doc])
    with pytest.raises(sv.WorkflowRunFailed):
        await _recover("do it", "wfo_ckpt")
    run = orch._runs["wfo_ckpt"]
    assert run.run_id == "wfo_ckpt"
    assert run.user_id == "u1" and run.retry_count == 2  # state restored, not a blank run
    assert list(orch._runs) == ["wfo_ckpt"]


# ── finding 6: lease maintenance follows the live durable flag ────────────────

async def test_maintenance_starts_when_durability_is_enabled_after_startup(monkeypatch):
    flag = {"on": False}
    monkeypatch.setattr(oq.runs_settings, "orchestrator_queue_durable", lambda: flag["on"])
    monkeypatch.setattr(oq.runs_settings, "lease_renew_s", lambda: 0.02)
    store, lease = RunStore(), RunLease()
    calls: list[str] = []

    async def job() -> str:
        calls.append("ran")
        return "ok"

    durable.register_job_kind(KIND, lambda p, rid: (job, (), {}))
    q = _queue(store, lease)
    await q.start()
    try:
        await _seed(store, "orphan", RunState.QUEUED, None)
        flag["on"] = True  # operator flips the live control; the lease loop must notice
        assert await _until(lambda: calls == ["ran"])
    finally:
        await q.stop()


async def test_leases_of_existing_entries_keep_renewing_after_durability_is_turned_off(monkeypatch):
    flag = {"on": True}
    monkeypatch.setattr(oq.runs_settings, "orchestrator_queue_durable", lambda: flag["on"])
    monkeypatch.setattr(oq.runs_settings, "lease_renew_s", lambda: 0.02)
    store, lease = RunStore(), RunLease()
    gate = asyncio.Event()

    async def job() -> str:
        await gate.wait()
        return "ok"

    durable.register_job_kind(KIND, lambda p, rid: (job, (), {}))
    q = _queue(store, lease)
    renewals: list[str] = []
    real = lease.renew

    async def spy(*a, **kw):
        renewals.append(a[0])
        return await real(*a, **kw)

    monkeypatch.setattr(lease, "renew", spy)
    await q.start()
    try:
        assert await q.enqueue("held", job, durable_job=(KIND, {})) is True
        assert await _until(lambda: q.active_count == 1)
        flag["on"] = False
        seen = len(renewals)
        assert await _until(lambda: len(renewals) > seen + 1)
    finally:
        gate.set()
        await q.stop()


# ── finding 8: stop() does not free leases of tasks that are still running ────

async def test_stop_keeps_the_lease_of_a_task_that_ignores_cancellation(monkeypatch):
    monkeypatch.setattr(oq, "_STOP_GRACE_S", 0.1, raising=False)
    store, lease = RunStore(), RunLease()
    gate = asyncio.Event()
    calls: list[str] = []

    async def stubborn() -> str:
        calls.append("start")
        while not gate.is_set():
            try:
                await asyncio.wait_for(gate.wait(), 5)
            except asyncio.CancelledError:
                pass  # swallows the cancel
        return "ok"

    durable.register_job_kind(KIND, lambda p, rid: (stubborn, (), {}))
    q = _queue(store, lease)
    await q.start()
    assert await q.enqueue("stuck", stubborn, durable_job=(KIND, {})) is True
    assert await _until(lambda: calls == ["start"])
    await q.stop()
    try:
        # the callable is still executing, so nobody else may take the run
        assert await lease.acquire(run_lease_key("stuck"), "other", 60.0, "stuck") is None
    finally:
        gate.set()
    assert await _until(lambda: q.active_count == 0)


async def test_stop_releases_the_leases_of_tasks_that_ended(monkeypatch):
    store, lease = RunStore(), RunLease()
    gate = asyncio.Event()

    async def job() -> str:
        await gate.wait()
        return "ok"

    durable.register_job_kind(KIND, lambda p, rid: (job, (), {}))
    q = _queue(store, lease)
    await q.start()
    assert await q.enqueue("polite", job, durable_job=(KIND, {})) is True
    assert await _until(lambda: q.active_count == 1)
    await q.stop()
    assert q.active_count == 0
    assert await lease.acquire(run_lease_key("polite"), "other", 60.0, "polite") is not None


# ── finding 9: losing the lease stops the local execution ─────────────────────

async def test_lost_lease_cancels_the_running_task(monkeypatch):
    store, lease = RunStore(), RunLease()
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def job() -> str:
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "ok"

    durable.register_job_kind(KIND, lambda p, rid: (job, (), {}))
    q = _queue(store, lease)
    await q.start()
    try:
        assert await q.enqueue("lost", job, durable_job=(KIND, {})) is True
        await asyncio.wait_for(started.wait(), 2)

        async def taken_over(*a, **kw):
            return False

        monkeypatch.setattr(lease, "renew", taken_over)
        await q._maintain()  # one lease loop pass: renewal fails, so the task must be stopped
        assert await _until(cancelled.is_set)
        assert await _until(lambda: q.active_count == 0)
        assert "lost" not in q._claimed
    finally:
        await q.stop()


# ── minor: cancel_active must not tear down a successor's claim ───────────────

async def test_cancel_active_leaves_a_successors_claim_alone(monkeypatch):
    monkeypatch.setattr(oq.runs_settings, "orchestrator_queue_durable", lambda: False)
    store, lease = RunStore(), RunLease()
    started = asyncio.Event()

    async def first() -> str:
        started.set()
        await asyncio.sleep(30)
        return "ok"

    async def second() -> str:
        await asyncio.sleep(30)
        return "ok"

    q = _queue(store, lease)
    await q.start()
    try:
        assert await q.enqueue("again", first) is True
        await asyncio.wait_for(started.wait(), 2)
        real_wait = asyncio.wait

        async def wait_then_successor(*a, **kw):
            out = await real_wait(*a, **kw)
            # the old task is done and its claim freed; a successor takes the id right now
            assert await q.enqueue("again", second) is True
            return out

        monkeypatch.setattr(oq.asyncio, "wait", wait_then_successor)
        assert await q.cancel_active("again") is True
        monkeypatch.setattr(oq.asyncio, "wait", real_wait)
        assert "again" in q._claimed
        assert [e.run_id for e in q._queue] + list(q._active) == ["again"]
    finally:
        await q.stop()
