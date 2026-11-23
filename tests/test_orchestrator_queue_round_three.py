"""CodeRabbit round three findings on the durable orchestrator queue (PR 2017)."""
from __future__ import annotations

import asyncio
from typing import Any, Callable

import pytest

from packages.config import control_overrides
from packages.runs.lease import RunLease, remaining_s, run_lease_key
from packages.runs.models import RunRecord, RunState
from packages.runs.store import RunStore
from packages.storage.sqlite import SQLiteStore
from services import orchestrator_queue as oq
from services import orchestrator_queue_durable as durable
from services.orchestrator_queue import OrchestratorQueue
from services.orchestrator_queue_durable import ACTOR, DurableLedger, RecordOutcome

KIND = "round3_kind"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_QUEUE_DURABLE", "true")  # durability is opt in; these tests cover it on
    monkeypatch.setattr(oq.runs_settings, "orchestrator_queue_durable", lambda: True)
    monkeypatch.setattr(durable, "_REGISTRY", {})
    yield
    control_overrides.apply_overrides({})


async def _until(cond: Callable[[], bool], timeout: float = 5.0) -> bool:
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


# ── follow-up 4663876895: an insert collision is not an admission ───────────────

class _PausingGet:
    """A store view whose first ``get`` returns, then waits for the gate."""

    def __init__(self, store: RunStore) -> None:
        self._store, self.reached, self.gate, self._first = store, asyncio.Event(), asyncio.Event(), True

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    async def get(self, run_id: str):
        rec = await self._store.get(run_id)
        if self._first:
            self._first = False
            self.reached.set()
            await self.gate.wait()
        return rec


async def test_stale_claimant_that_loses_the_insert_race_is_not_admitted():
    store, lease = RunStore(), RunLease()
    paused = _PausingGet(store)
    a = DurableLedger(paused, lease, holder="a")
    b = DurableLedger(store, lease, holder="b")
    task = asyncio.create_task(a.record("race", (KIND, {})))
    await asyncio.wait_for(paused.reached.wait(), 5)
    # A read "no record" and is paused; its lease lapses and B takes over and creates the record.
    await lease.release(run_lease_key("race"), "a", a._tokens["race"])
    assert await b.record("race", (KIND, {})) is RecordOutcome.CLAIMED
    paused.gate.set()
    outcome = await asyncio.wait_for(task, 5)
    assert outcome is RecordOutcome.HELD_ELSEWHERE
    assert "race" not in a._tokens
    rec = await store.get("race")
    assert rec.lease_token == b._tokens["race"] == 2


def _db_queue(db) -> OrchestratorQueue:
    return OrchestratorQueue(max_concurrent=2, store=RunStore(db), lease=RunLease(db))


async def _idle(*queues: OrchestratorQueue) -> None:
    for _ in range(300):
        if all(q.queue_depth == 0 and q.active_count == 0 for q in queues):
            await asyncio.sleep(0.2)
            return
        await asyncio.sleep(0.02)


def _stop_lease_loops(*queues: OrchestratorQueue) -> None:
    for q in queues:
        if q._lease_task is not None:
            q._lease_task.cancel()


# ── follow-up 4663875908: a completion that could not be written survives shutdown ──

async def _finish_with_store_down(db, calls: list[str], *, fail: str) -> OrchestratorQueue:
    """A queue whose job finishes while the store refuses the completion write."""
    qa = _db_queue(db)
    down = {"on": False}
    real = getattr(qa._store, fail)

    async def flaky(*a, **kw):
        if down["on"]:
            raise RuntimeError("store down")
        return await real(*a, **kw)

    setattr(qa._store, fail, flaky)

    async def job(run_id: str) -> str:
        calls.append(run_id)
        down["on"] = True
        return "ok"

    durable.register_job_kind(KIND, lambda p, rid: (job, (rid,), {}))
    assert await qa.enqueue("R", job, "R", durable_job=(KIND, {})) is True
    await qa.start()
    assert await _until(lambda: calls and qa.active_count == 0)
    assert "R" in qa._ledger._pending
    return qa


async def test_stop_keeps_the_lease_of_an_unwritten_completion(tmp_path):
    db = SQLiteStore(str(tmp_path / "s.sqlite"))
    calls: list[str] = []
    qa = await _finish_with_store_down(db, calls, fail="get")
    await qa.stop()  # the completion write still fails: the lease must not be released
    qb = _db_queue(db)
    await qb.start()
    await _idle(qb)
    assert calls == ["R"]
    _stop_lease_loops(qa, qb)
    await qb.stop()


async def test_a_completion_marker_stops_a_second_queue_rerunning_after_process_loss(tmp_path):
    db = SQLiteStore(str(tmp_path / "s.sqlite"))
    calls: list[str] = []
    qa = await _finish_with_store_down(db, calls, fail="transition")
    ledger = qa._ledger
    # the process dies: its lease lapses, the state write never happened
    await RunLease(db).release(run_lease_key("R"), ledger.holder, ledger._tokens["R"])
    qb = _db_queue(db)
    await qb.start()
    await _idle(qb)
    assert calls == ["R"]
    assert (await qb._store.get("R")).state is RunState.SUCCEEDED
    _stop_lease_loops(qa, qb)
    await qb.stop()


async def test_enqueueing_a_run_that_carries_a_completion_marker_does_not_run_it_again():
    store, lease = RunStore(), RunLease()
    await _seed(store, "m", RunState.RUNNING, None, completion={"state": "succeeded", "reason": None})
    ledger = DurableLedger(store, lease, holder="h")
    assert await ledger.record("m", (KIND, {})) is RecordOutcome.ALREADY_TERMINAL
    assert (await store.get("m")).state is RunState.SUCCEEDED
    assert "m" not in ledger._tokens


# ── follow-up 4663874514: held queue-owned records cannot hide an older recoverable one ──

async def test_reconcile_pages_past_many_newer_held_queue_records():
    store, lease = RunStore(), RunLease()
    durable.register_job_kind(KIND, lambda p, rid: (asyncio.sleep, (0,), {}))
    await _seed(store, "old-recoverable", RunState.QUEUED, None, created_at=1.0)
    held = {f"held-{i}" for i in range(durable._SCAN_LIMIT + 20)}
    for i, run_id in enumerate(sorted(held)):
        await _seed(store, run_id, RunState.QUEUED, None, created_at=100.0 + i)
    ledger = DurableLedger(store, lease, holder="h")
    assert [c.run_id for c in await ledger.reconcile(skip=held)] == ["old-recoverable"]


async def test_store_list_skips_a_page_of_the_newest_first_order():
    store = RunStore()
    for i in range(5):
        await _seed(store, f"p{i}", RunState.QUEUED, None, created_at=float(i))
    page = await store.list(state=RunState.QUEUED, initiated_by=ACTOR, limit=2, skip=2)
    assert [r.run_id for r in page] == ["p2", "p1"]


# ── follow-up 4663877546: a cancelled reconcile hands back what it claimed ────────

async def test_cancelled_reconcile_releases_the_runs_it_already_claimed():
    store, lease = RunStore(), RunLease()
    durable.register_job_kind(KIND, lambda p, rid: (asyncio.sleep, (0,), {}))
    await _seed(store, "run1", RunState.QUEUED, None, created_at=1.0)
    await _seed(store, "run2", RunState.QUEUED, None, created_at=2.0)
    q = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    reached, gate = asyncio.Event(), asyncio.Event()
    real_acquire = lease.acquire

    async def acquire(key, *a, **kw):
        if key == run_lease_key("run2"):
            reached.set()
            await gate.wait()
        return await real_acquire(key, *a, **kw)

    lease.acquire = acquire
    task = asyncio.create_task(q.reconcile())
    await asyncio.wait_for(reached.wait(), 5)
    assert "run1" in q._claimed  # claimed, not yet handed to the queue
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert q._claimed == set() and q.queue_depth == 0
    assert q._ledger._tokens == {}
    assert remaining_s(await lease.current(run_lease_key("run1"))) == 0
    lease.acquire = real_acquire
    assert sorted(await q.reconcile()) == ["run1", "run2"]


# ── follow-up 4663874378: no blank restart when a RUNNING workflow's checkpoint is unusable ──

class _Orch:
    def __init__(self, load: str) -> None:
        self.load, self.executed = load, []

    async def load_checkpointed_run(self, run_id: str, refresh: bool = False):
        if self.load == "raises":
            raise RuntimeError("checkpoint store down")
        return object() if self.load == "found" else None

    async def execute(self, req, resume_run_id=None):
        self.executed.append(resume_run_id)


async def _recover_workflow(monkeypatch, state: RunState, load: str):
    from services import orchestrator_supervisor as sup
    from services.workflow_orchestrator import ExecutionRequest

    sup.register_queue_jobs()
    orch = _Orch(load)
    monkeypatch.setattr(sup.OrchestratorSupervisor, "_get_orchestrator", staticmethod(lambda: orch))
    kind, payload = sup.workflow_execute_job(ExecutionRequest(request="do it", user_id="u1"))
    store, lease = RunStore(), RunLease()
    await store.create(RunRecord(run_id="wf", workflow_id="wf", state=state, initiated_by=ACTOR,
                                 dispatch={"kind": kind, "payload": payload}))
    q = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    await q.start()
    await _idle(q)
    _stop_lease_loops(q)
    await q.stop()
    return orch, await store.get("wf")


@pytest.mark.parametrize("load", ["none", "raises"])
async def test_a_previously_running_workflow_without_a_checkpoint_fails_instead_of_restarting(
        monkeypatch, load):
    orch, rec = await _recover_workflow(monkeypatch, RunState.RUNNING, load)
    assert orch.executed == []
    assert rec.state is RunState.FAILED and "CheckpointUnavailable" in (rec.failure_reason or "")


async def test_a_workflow_with_a_checkpoint_and_a_never_started_one_still_run(monkeypatch):
    orch, rec = await _recover_workflow(monkeypatch, RunState.RUNNING, "found")
    assert orch.executed == ["wf"] and rec.state is RunState.SUCCEEDED
    orch, rec = await _recover_workflow(monkeypatch, RunState.QUEUED, "none")
    assert orch.executed == ["wf"] and rec.state is RunState.SUCCEEDED


# ── follow-up 4663879543: a process that cannot renew fences itself before expiry ──

async def _running_job_queue(monkeypatch):
    """A queue running one job that never ends, ttl 12 s, renew interval 4 s, a controllable clock."""
    monkeypatch.setattr(durable.runs_settings, "lease_ttl_s", lambda: 12)
    monkeypatch.setattr(durable.runs_settings, "lease_renew_s", lambda: 4)
    clock = {"t": 1000.0}
    monkeypatch.setattr(durable, "_monotonic", lambda: clock["t"])
    store, lease = RunStore(), RunLease()

    async def job() -> None:
        await asyncio.sleep(3600)

    durable.register_job_kind(KIND, lambda p, rid: (job, (), {}))
    q = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    assert await q.enqueue("R", job, durable_job=(KIND, {})) is True
    await q.start()
    _stop_lease_loops(q)  # the test drives the lease passes itself
    assert await _until(lambda: q.is_active("R"))
    return q, lease, clock


async def test_failing_renewals_cancel_the_local_task_before_the_lease_expires(monkeypatch):
    q, lease, clock = await _running_job_queue(monkeypatch)

    async def broken(*a, **kw):
        raise RuntimeError("store unreachable")

    lease.renew = broken
    clock["t"] += 4
    await q._maintain()
    assert q.is_active("R")  # still inside the safe window
    clock["t"] += 4
    await q._maintain()  # 8 s without a renewal: ttl 12 minus one renew interval
    assert await _until(lambda: not q.is_active("R")), "the task kept running on a lease it cannot renew"
    assert remaining_s(await lease.current(run_lease_key("R"))) > 0  # fenced before another process could take over
    assert q.still_owns("R") is False
    await q.stop()


async def test_still_owns_is_true_while_renewals_succeed_and_false_for_unknown_runs(monkeypatch):
    q, lease, clock = await _running_job_queue(monkeypatch)
    for _ in range(4):
        clock["t"] += 4
        await q._maintain()
        assert q.still_owns("R") is True
    clock["t"] += 3
    assert q.still_owns("R") is True
    assert q.still_owns("never-ran") is False
    monkeypatch.setattr(oq, "_queue", q)
    assert oq.still_owns("R") is True and oq.still_owns("never-ran") is False  # the module helper for jobs
    await q.stop()
