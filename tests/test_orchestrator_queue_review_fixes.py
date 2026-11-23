"""CodeRabbit review findings on the durable orchestrator queue (PR 2017)."""
from __future__ import annotations

import asyncio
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
    monkeypatch.delenv("ORCHESTRATOR_QUEUE_DURABLE", raising=False)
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
