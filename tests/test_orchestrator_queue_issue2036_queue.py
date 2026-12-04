"""Issue #2036: open CodeRabbit findings on the durable queue and its ledger (PR #2017)."""
from __future__ import annotations

import asyncio
from typing import Callable

import pytest

from packages.config import control_overrides
from packages.runs.lease import RunLease, run_lease_key
from packages.runs.models import RunState
from packages.runs.store import RunStore
from services import orchestrator_queue as oq
from services import orchestrator_queue_durable as durable
from services.orchestrator_queue import OrchestratorQueue
from services.orchestrator_queue_durable import START_PENDING, DurableLedger, RecordOutcome

KIND = "issue2036_kind"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_QUEUE_DURABLE", "true")  # durability is opt in; these tests cover it on
    monkeypatch.setattr(oq.runs_settings, "orchestrator_queue_durable", lambda: True)
    monkeypatch.setattr(durable, "_REGISTRY", {})
    monkeypatch.setattr(durable, "_SETTLE_BACKOFF_S", 0.0)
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


async def _shutdown(q: OrchestratorQueue) -> None:
    await q.stop()
    if q._lease_task is not None:
        q._lease_task.cancel()


# ── 4665143103: pending outcomes stay bound to the token they were recorded under ──

async def test_a_pending_outcome_is_not_written_under_a_successors_token():
    store, lease = RunStore(), RunLease()
    led = DurableLedger(store, lease, holder="a")
    state = {"down": False, "armed": False}
    reached, gate = asyncio.Event(), asyncio.Event()
    real_get = store.get

    async def get(run_id, *a, **kw):
        if state["down"]:
            raise RuntimeError("store down")
        if state["armed"] and run_id == "A":
            state["armed"] = False
            reached.set()
            await gate.wait()
        return await real_get(run_id, *a, **kw)

    store.get = get
    for rid in ("A", "B"):
        assert await led.record(rid, (KIND, {})) is RecordOutcome.CLAIMED
        assert await led.started(rid)
    state["down"] = True
    await led.finished("A", False, "boom")
    await led.finished("B", False, "boom")
    assert {"A", "B"} <= led.pending_ids()
    state["down"], state["armed"] = False, True
    background = asyncio.create_task(led.flush_pending())  # waits on A
    await asyncio.wait_for(reached.wait(), 5)
    await led.flush_pending()  # the shutdown flush settles A and B and frees both leases
    assert (await store.get("B")).state is RunState.FAILED
    assert await led.record("B", (KIND, {})) is RecordOutcome.CLAIMED  # a retry under a new token
    assert await led.started("B")
    gate.set()
    await asyncio.wait_for(background, 5)
    rec = await store.get("B")
    assert rec.state is RunState.RUNNING and rec.completion is None
    assert "B" in led._tokens


async def test_a_pending_start_rollback_is_not_applied_under_a_successors_token():
    store, lease = RunStore(), RunLease()
    led = DurableLedger(store, lease, holder="a")
    state = {"fail": False, "armed": False, "blocked": None}
    reached, gate = asyncio.Event(), asyncio.Event()
    real_update = store.update

    def rollback(fields) -> bool:
        return fields.get("state") == RunState.QUEUED and "started_at" in fields

    async def update(run_id, fields, *a, **kw):
        clearing = "dispatch" in fields and START_PENDING not in (fields["dispatch"] or {})
        if state["fail"] and (clearing or rollback(fields)):
            raise RuntimeError("store down")
        if state["armed"] and rollback(fields):  # whichever rollback the flush reaches first
            state["armed"], state["blocked"] = False, run_id
            reached.set()
            await gate.wait()
        return await real_update(run_id, fields, *a, **kw)

    store.update = update
    for rid in ("U1", "U2"):
        assert await led.record(rid, (KIND, {})) is RecordOutcome.CLAIMED
    state["fail"] = True
    assert not await led.started("U1") and not await led.started("U2")
    assert {"U1", "U2"} <= led.pending_ids()
    state["fail"], state["armed"] = False, True
    background = asyncio.create_task(led.flush_pending())  # waits on its first rollback
    await asyncio.wait_for(reached.wait(), 5)
    other = "U2" if state["blocked"] == "U1" else "U1"
    await led.flush_pending()  # rolls both back and frees both leases
    assert await led.record(other, (KIND, {})) is RecordOutcome.CLAIMED
    assert await led.started(other)
    gate.set()
    await asyncio.wait_for(background, 5)
    assert (await store.get(other)).state is RunState.RUNNING
    assert other in led._tokens


# ── 4665143112: cancel_active keeps the lease of a finished run whose outcome is pending ──

async def test_cancel_active_during_the_settle_backoff_keeps_the_pending_completion(monkeypatch):
    monkeypatch.setattr(durable, "_SETTLE_BACKOFF_S", 30.0)
    store, lease = RunStore(), RunLease()
    q = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    down = {"on": False, "failed": asyncio.Event()}
    real_get = store.get
    calls: list[str] = []

    async def flaky_get(*args, **kwargs):
        if down["on"]:
            down["failed"].set()
            raise RuntimeError("store down")
        return await real_get(*args, **kwargs)

    store.get = flaky_get

    async def job(run_id: str) -> str:
        calls.append(run_id)
        down["on"] = True
        return "ok"

    durable.register_job_kind(KIND, lambda p, rid: (job, (rid,), {}))
    assert await q.enqueue("R", job, "R", durable_job=(KIND, {})) is True
    await q.start()
    await asyncio.wait_for(down["failed"].wait(), 5)  # the first settle write failed: backing off
    assert await q.cancel_active("R") is True
    led = q._ledger
    assert "R" in led.pending_ids() and "R" in led._tokens
    doc = await lease.current(run_lease_key("R"))
    assert doc["holder"] == led.holder and doc["token"] == led._tokens["R"]
    assert await q.enqueue("R", job, "R", durable_job=(KIND, {})) is False  # never run twice
    down["on"] = False
    await led.flush_pending()
    assert (await store.get("R")).state is RunState.SUCCEEDED
    assert "R" not in led._tokens and calls == ["R"]
    await _shutdown(q)


# ── 4665143119: a renewal result applies only to the token that was renewed ──

async def _renewal_racing_a_retry(monkeypatch, outcome: bool):
    clock = {"t": 100.0}
    monkeypatch.setattr(durable, "_monotonic", lambda: clock["t"])
    store, lease = RunStore(), RunLease()
    led = DurableLedger(store, lease, holder="a")
    assert await led.record("X", (KIND, {})) is RecordOutcome.CLAIMED
    assert await led.started("X")
    reached, gate = asyncio.Event(), asyncio.Event()
    real_renew = lease.renew

    async def renew(key, holder, token, ttl, **kw):
        if token == 1:
            reached.set()
            await gate.wait()
            return outcome
        return await real_renew(key, holder, token, ttl, **kw)

    lease.renew = renew
    lost: list[str] = []
    renewal = asyncio.create_task(led.renew_all(on_lost=lost.append, flush=False))
    await asyncio.wait_for(reached.wait(), 5)
    await led.finished("X", False, "boom")  # settles FAILED and frees token 1
    clock["t"] = 200.0
    assert await led.record("X", (KIND, {})) is RecordOutcome.CLAIMED  # the retry holds token 2
    assert led._tokens["X"] == 2
    gate.set()
    return led, lost, await asyncio.wait_for(renewal, 5)


async def test_a_failed_renewal_of_an_old_token_does_not_drop_the_retry(monkeypatch):
    led, lost, result = await _renewal_racing_a_retry(monkeypatch, False)
    assert led._tokens.get("X") == 2 and lost == [] and result == []


async def test_a_successful_renewal_of_an_old_token_does_not_move_the_retrys_window(monkeypatch):
    led, lost, result = await _renewal_racing_a_retry(monkeypatch, True)
    assert led._tokens.get("X") == 2 and led._renewed["X"] == 200.0


# ── 4665143133: recovered jobs are handed off before the housekeeping bound can drop them ──

async def test_a_housekeeping_reconcile_slow_in_total_hands_its_claims_to_the_queue(monkeypatch):
    monkeypatch.setattr(oq.runs_settings, "lease_renew_s", lambda: 0.05)  # housekeeping bound: 0.5 s
    store, lease = RunStore(), RunLease()
    old = DurableLedger(store, lease, holder="old")
    for rid in ("R1", "R2", "R3"):
        assert await old.record(rid, (KIND, {})) is RecordOutcome.CLAIMED
        await lease.release(run_lease_key(rid), "old", old._tokens[rid])
        await asyncio.sleep(0.01)  # distinct created_at: R1 is claimed first

    async def job(run_id: str) -> None:
        return None

    durable.register_job_kind(KIND, lambda p, rid: (job, (rid,), {}))
    q = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    real_acquire = lease.acquire

    async def slow_acquire(key, holder, ttl, run_id=None, **kw):
        await asyncio.sleep(0.2)  # each claim is quick; three of them outlast the bound
        return await real_acquire(key, holder, ttl, run_id, **kw)

    lease.acquire = slow_acquire
    await q._housekeep(True)
    queued = [e.run_id for e in q._queue]
    assert queued and queued == ["R1", "R2"][: len(queued)], queued
    for rid in queued:
        assert rid in q._claimed and rid in q._ledger._tokens
        assert (await lease.current(run_lease_key(rid)))["holder"] == q._ledger.holder


# ── 4665143145: the completion marker is read after the new fence is installed ──

async def test_a_completion_written_before_the_fence_install_is_settled_not_redispatched():
    store, lease = RunStore(), RunLease()
    a = DurableLedger(store, lease, holder="a")
    b = DurableLedger(store, lease, holder="b")
    calls: list[str] = []

    async def job(run_id: str) -> None:
        calls.append(run_id)

    durable.register_job_kind(KIND, lambda p, rid: (job, (rid,), {}))
    assert await a.record("C", (KIND, {})) is RecordOutcome.CLAIMED
    assert await a.started("C")
    await lease.release(run_lease_key("C"), "a", a._tokens["C"])  # a's lease lapses, a still finishes
    real_get, real_update = store.get, store.update
    armed = {"on": True}

    async def get(run_id, *args, **kwargs):
        rec = await real_get(run_id, *args, **kwargs)
        if armed["on"]:
            armed["on"] = False
            # The old owner writes its completion after the successor's read, before its install.
            assert await real_update("C", {"completion": {"state": "succeeded", "reason": None}}, token=1)
        return rec

    store.get = get
    assert await b._claim("C") is None
    rec = await real_get("C")
    assert rec.state is RunState.SUCCEEDED and "C" not in b._tokens


# ── 4665143153: lease maintenance runs before the drain can execute durable work ──

async def test_the_lease_loop_renews_a_running_job_while_the_startup_reconcile_is_stalled(monkeypatch):
    monkeypatch.setattr(oq.runs_settings, "lease_renew_s", lambda: 0.05)
    store, lease = RunStore(), RunLease()
    q = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    running, finish = asyncio.Event(), asyncio.Event()

    async def job(run_id: str) -> None:
        running.set()
        await finish.wait()

    durable.register_job_kind(KIND, lambda p, rid: (job, (rid,), {}))
    assert await q.enqueue("J", job, "J", durable_job=(KIND, {})) is True
    renewed: list[int] = []
    real_renew, real_list = lease.renew, store.list
    scan = asyncio.Event()

    async def renew(key, holder, token, ttl, **kw):
        renewed.append(token)
        return await real_renew(key, holder, token, ttl, **kw)

    async def stalled_list(*args, **kwargs):
        await scan.wait()
        return await real_list(*args, **kwargs)

    lease.renew, store.list = renew, stalled_list
    starting = asyncio.create_task(q.start())
    await asyncio.wait_for(running.wait(), 5)  # the drain runs J while the startup scan is stalled
    renewed.clear()
    assert await _until(lambda: len(renewed) >= 2, 2.0), "no lease renewal while J executes"
    scan.set()
    finish.set()
    await asyncio.wait_for(starting, 5)
    await _shutdown(q)


# ── 4665143161: the shutdown settlement flush is bounded ──

async def test_stop_returns_while_a_pending_settlement_hangs_and_keeps_its_lease(monkeypatch):
    monkeypatch.setattr(oq, "_STOP_GRACE_S", 0.2)
    store, lease = RunStore(), RunLease()
    q = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    mode = {"m": "ok"}
    hang = asyncio.Event()
    real_get = store.get

    async def get(*args, **kwargs):
        if mode["m"] == "down":
            raise RuntimeError("store down")
        if mode["m"] == "hang":
            await hang.wait()
        return await real_get(*args, **kwargs)

    store.get = get

    async def job(run_id: str) -> str:
        mode["m"] = "down"
        return "ok"

    durable.register_job_kind(KIND, lambda p, rid: (job, (rid,), {}))
    assert await q.enqueue("S", job, "S", durable_job=(KIND, {})) is True
    await q.start()
    assert await _until(lambda: "S" in q._ledger.pending_ids() and not q.is_active("S"))
    mode["m"] = "hang"
    await asyncio.wait_for(q.stop(), 3.0)
    led = q._ledger
    assert "S" in led.pending_ids() and "S" in led._tokens
    doc = await lease.current(run_lease_key("S"))
    assert doc["holder"] == led.holder and doc["token"] == led._tokens["S"]
    assert q._lease_task is not None and not q._lease_task.done()  # it keeps retrying the write
    mode["m"] = "ok"
    hang.set()
    q._lease_task.cancel()


# ── 4665143175: a lost lease is cancelled once, by its own callback, never again by run id ──

async def test_a_lost_lease_pass_does_not_cancel_a_successor_with_the_same_run_id():
    q = OrchestratorQueue(max_concurrent=2)
    old = asyncio.create_task(asyncio.sleep(10))
    successor = asyncio.create_task(asyncio.sleep(10))

    class _Ledger:
        async def renew_all(self, on_lost=None, *, flush=True):
            on_lost("X")  # cancels the old task as its lease settles
            await asyncio.sleep(0)
            q._active["X"] = successor  # the old task left; a successor took the id
            return ["X"]

        async def flush_pending(self) -> None:
            return None

        def pending_ids(self) -> frozenset[str]:
            return frozenset()

    q._ledger = _Ledger()
    q._active["X"] = old
    await q._maintain()
    await asyncio.sleep(0)
    assert old.cancelled()
    assert not successor.done(), "the successor was cancelled by a replayed lease loss"
    successor.cancel()
    if q._housekeeping is not None:
        await asyncio.gather(q._housekeeping, return_exceptions=True)


# ── 4665143179: a job never runs unless the lease is still held at its start ──

async def _lease_taken_before_install(store: RunStore, lease: RunLease, led: DurableLedger, rid: str) -> None:
    await lease.release(run_lease_key(rid), led.holder, led._tokens[rid])
    assert await lease.acquire(run_lease_key(rid), "successor", 600, rid) is not None


async def test_started_refuses_a_run_whose_lease_a_successor_took_before_installing_its_fence():
    store, lease = RunStore(), RunLease()
    led = DurableLedger(store, lease, holder="a")
    assert await led.record("L", (KIND, {})) is RecordOutcome.CLAIMED
    await _lease_taken_before_install(store, lease, led, "L")
    assert await led.started("L") is False
    assert (await store.get("L")).state is RunState.QUEUED  # rolled back: the successor runs it fresh


async def test_the_queue_does_not_invoke_a_job_whose_lease_moved_on_while_it_was_queued():
    store, lease = RunStore(), RunLease()
    q = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    calls: list[str] = []

    async def job(run_id: str) -> None:
        calls.append(run_id)

    durable.register_job_kind(KIND, lambda p, rid: (job, (rid,), {}))
    assert await q.enqueue("Q", job, "Q", durable_job=(KIND, {})) is True
    await _lease_taken_before_install(store, lease, q._ledger, "Q")
    await q.start()
    assert await _until(lambda: q.queue_depth == 0 and q.active_count == 0)
    await asyncio.sleep(0.1)
    assert calls == []
    await _shutdown(q)
