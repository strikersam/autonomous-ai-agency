"""Round 4 verifier defects: a FAILED retry is a real claim, a store outage fails closed, fenced abandon."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from packages.config import control_overrides
from packages.runs.lease import RunLease, remaining_s, run_lease_key
from packages.runs.models import RunState
from packages.runs.store import RunStore
from packages.storage.sqlite import SQLiteStore
from services import orchestrator_queue as oq
from services import orchestrator_queue_durable as durable
from services import orchestrator_supervisor as sup_mod
from services.orchestrator_queue import OrchestratorQueue

KIND = "r4_kind"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_QUEUE_DURABLE", "true")  # durability is opt in; these tests cover it on
    monkeypatch.setattr(durable, "_REGISTRY", {})
    yield
    control_overrides.apply_overrides({})


def _queue(db, lease=None) -> OrchestratorQueue:
    return OrchestratorQueue(max_concurrent=2, store=RunStore(db), lease=lease or RunLease(db))


async def _settle(*qs) -> None:
    for _ in range(300):
        if all(q.queue_depth == 0 and q.active_count == 0 for q in qs):
            await asyncio.sleep(0.05)
            return
        await asyncio.sleep(0.02)


async def test_failed_run_retry_is_claimed_by_one_instance_only(tmp_path):
    db = SQLiteStore(str(tmp_path / "s.sqlite"))
    calls: list[str] = []

    async def boom(run_id: str) -> None:
        calls.append("seed")
        raise RuntimeError("seed")

    async def slow(run_id: str) -> str:
        calls.append(run_id)
        await asyncio.sleep(0.6)
        return "ok"

    durable.register_job_kind(KIND, lambda p, rid: (slow, (rid,), {}))
    seed = _queue(db)
    await seed.enqueue("R8", boom, "R8", durable_job=(KIND, {}))
    await seed.start()
    await _settle(seed)
    await seed.stop()
    assert (await seed._store.get("R8")).state is RunState.FAILED
    calls.clear()
    qa, qb = _queue(db), _queue(db)
    assert await qa.enqueue("R8", slow, "R8", durable_job=(KIND, {})) is True
    assert (await qa._store.get("R8")).state is RunState.QUEUED
    await qa.start()
    for _ in range(100):
        if qa.is_active("R8"):
            break
        await asyncio.sleep(0.02)
    assert await qb.enqueue("R8", slow, "R8", durable_job=(KIND, {})) is False
    await qb.start()
    await _settle(qa, qb)
    await qa.stop()
    await qb.stop()
    assert calls == ["R8"]
    rec = await qa._store.get("R8")
    assert rec.state is RunState.SUCCEEDED and rec.attempt == 2


class _BrokenLease(RunLease):
    async def acquire(self, *a, **k):
        raise RuntimeError("store unavailable")


class _BrokenGetStore(RunStore):
    async def get(self, run_id):
        raise RuntimeError("store unavailable")


@pytest.mark.parametrize("broken", ["lease", "store"])
async def test_store_outage_fails_closed(tmp_path, broken):
    db = SQLiteStore(str(tmp_path / "s.sqlite"))
    calls: list[str] = []

    async def job(run_id: str) -> None:
        calls.append(run_id)

    if broken == "lease":
        q = OrchestratorQueue(max_concurrent=2, store=RunStore(db), lease=_BrokenLease(db))
    else:
        q = OrchestratorQueue(max_concurrent=2, store=_BrokenGetStore(db), lease=RunLease(db))
    assert await q.enqueue("R6", job, "R6", durable_job=(KIND, {})) is False
    await q.start()
    await _settle(q)
    await q.stop()
    assert calls == [] and q.queue_depth == 0 and "R6" not in q._claimed
    doc = await RunLease(db).current(run_lease_key("R6"))
    assert doc is None or remaining_s(doc) <= 0


async def test_store_outage_with_flag_off_still_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_QUEUE_DURABLE", "false")
    db = SQLiteStore(str(tmp_path / "s.sqlite"))
    calls: list[str] = []

    async def job(run_id: str) -> None:
        calls.append(run_id)

    q = OrchestratorQueue(max_concurrent=2, store=RunStore(db), lease=_BrokenLease(db))
    assert await q.enqueue("R9", job, "R9") is True
    await q.start()
    await _settle(q)
    await q.stop()
    assert calls == ["R9"]


async def test_abandon_with_a_lost_fence_neither_fails_nor_alerts(tmp_path, monkeypatch):
    db = SQLiteStore(str(tmp_path / "s.sqlite"))
    q = _queue(db)
    started = asyncio.Event()

    async def stubborn(run_id: str) -> str:
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(0.6)
        return "late"

    await q.enqueue("S2", stubborn, "S2", durable_job=(KIND, {}))
    await q.start()
    await asyncio.wait_for(started.wait(), 5)
    # another instance took the run over: the store token no longer matches ours
    await q._store.update("S2", {"lease_token": 999})
    run = SimpleNamespace(run_id="S2", status="running", retry_count=0, error=None, _request=SimpleNamespace())
    monkeypatch.setattr(oq, "_queue", q)
    real_cancel = q.cancel_active
    monkeypatch.setattr(q, "cancel_active", lambda rid: real_cancel(rid, timeout=0.1))
    sup = sup_mod.OrchestratorSupervisor()
    await sup._requeue_stalled(run, SimpleNamespace(execute=stubborn), 0)
    assert run.status != "failed"
    assert sup._state.alerts_emitted == 0
    assert (await q._store.get("S2")).state is RunState.RUNNING
    assert await q.abandon_active("S2", "x") is False
    await q.stop()


async def test_a_refused_requeue_is_reported_and_does_not_use_a_retry(monkeypatch):
    class _Refusing:
        def is_active(self, run_id): return False
        async def enqueue(self, *a, **k): return False

    monkeypatch.setattr(oq, "_queue", _Refusing())
    run = SimpleNamespace(run_id="R5", status="running", retry_count=1, error=None, _request=SimpleNamespace())
    sup = sup_mod.OrchestratorSupervisor()
    await sup._requeue_stalled(run, SimpleNamespace(execute=lambda *a, **k: None), 1)
    assert run.status == "running" and run.retry_count == 1  # not "queued", retry not spent
    assert sup._state.alerts_emitted == 0


async def test_an_approved_run_the_queue_refuses_is_not_reported_queued(monkeypatch):
    from services import workflow_orchestrator as wo

    class _Refusing:
        async def enqueue(self, *a, **k): return False

    monkeypatch.setattr(oq, "_queue", _Refusing())
    orch = object.__new__(wo.WorkflowOrchestrator)

    class _Checkpoints:  # issue 2036: with the flag on the approval is saved before the enqueue
        async def save_strict(self, run): return None

    orch._checkpoint_store = _Checkpoints()
    run = SimpleNamespace(run_id="A1", status="approved", _request=SimpleNamespace())
    monkeypatch.setattr(orch, "approve", lambda run_id, approved_by="human": run, raising=False)
    monkeypatch.setattr(sup_mod, "workflow_execute_job", lambda req: (KIND, {}))
    got = await orch.approve_async("A1")
    assert got.status == "approved"  # never "queued" when nothing was queued
