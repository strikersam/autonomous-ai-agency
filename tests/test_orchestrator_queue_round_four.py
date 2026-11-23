"""CodeRabbit round four findings on the durable orchestrator queue (PR 2017)."""
from __future__ import annotations

import asyncio
from typing import Callable

import pytest

from packages.config import control_overrides
from packages.runs.lease import RunLease, remaining_s, run_lease_key
from packages.runs.models import RunState
from packages.runs.store import RunStore
from packages.storage.sqlite import SQLiteStore
from services import orchestrator_queue as oq
from services import orchestrator_queue_durable as durable
from services.orchestrator_queue import OrchestratorQueue
from services.orchestrator_queue_durable import DurableLedger, RecordOutcome

KIND = "round4_kind"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("ORCHESTRATOR_QUEUE_DURABLE", raising=False)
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


# ── follow-up 4664163720: the first insert is not an admission once the lease moved on ──

async def test_a_claimant_whose_lease_moved_on_during_the_created_event_is_not_admitted():
    store, lease = RunStore(), RunLease()
    reached, gate = asyncio.Event(), asyncio.Event()
    real_append = store.append_event
    first = {"pending": True}

    async def pausing_append(run_id, kind, *a, **kw):
        if kind == "created" and first["pending"]:
            first["pending"] = False
            reached.set()
            await gate.wait()
        return await real_append(run_id, kind, *a, **kw)

    store.append_event = pausing_append
    a = DurableLedger(store, lease, holder="a")
    b = DurableLedger(store, lease, holder="b")
    task = asyncio.create_task(a.record("first-insert", (KIND, {})))
    await asyncio.wait_for(reached.wait(), 5)
    # A inserted its record under token 1 and is paused writing the created event; its lease
    # lapses and B takes over with token 2.
    await lease.release(run_lease_key("first-insert"), "a", a._tokens["first-insert"])
    assert await b.record("first-insert", (KIND, {})) is RecordOutcome.CLAIMED
    gate.set()
    assert await asyncio.wait_for(task, 5) is RecordOutcome.HELD_ELSEWHERE
    assert "first-insert" not in a._tokens
    rec = await store.get("first-insert")
    assert rec.lease_token == b._tokens["first-insert"] == 2


# ── follow-up 4664168325: a cancelled settle keeps the completion pending ─────────

def _db_queue(db) -> OrchestratorQueue:
    return OrchestratorQueue(max_concurrent=2, store=RunStore(db), lease=RunLease(db))


async def test_stopping_during_the_settle_backoff_keeps_the_lease_so_the_job_is_not_rerun(
        tmp_path, monkeypatch):
    monkeypatch.setattr(durable, "_SETTLE_BACKOFF_S", 30.0)
    db = SQLiteStore(str(tmp_path / "s.sqlite"))
    calls: list[str] = []
    qa = _db_queue(db)
    down = {"on": False, "failed": asyncio.Event()}
    real_get = qa._store.get

    async def flaky_get(*args, **kwargs):
        if down["on"]:
            down["failed"].set()
            raise RuntimeError("store down")
        return await real_get(*args, **kwargs)

    qa._store.get = flaky_get

    async def job(run_id: str) -> str:
        calls.append(run_id)
        down["on"] = True
        return "ok"

    durable.register_job_kind(KIND, lambda p, rid: (job, (rid,), {}))
    assert await qa.enqueue("R", job, "R", durable_job=(KIND, {})) is True
    await qa.start()
    await asyncio.wait_for(down["failed"].wait(), 5)  # the first write failed: the settle is backing off
    await qa.stop()  # cancels the task inside the backoff; the store is still down
    assert "R" in qa._ledger._pending
    qb = _db_queue(db)
    await qb.start()
    for _ in range(100):
        if qb.queue_depth == 0 and qb.active_count == 0:
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.2)
    assert calls == ["R"]
    for q in (qa, qb):
        if q._lease_task is not None:
            q._lease_task.cancel()
    await qb.stop()


