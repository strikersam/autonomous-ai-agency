"""Round 3 verifier defects: admission race on a finished run, and a late result after the supervisor failed a run."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from packages.config import control_overrides
from packages.runs.lease import RunLease
from packages.runs.models import RunState
from packages.runs.store import RunStore
from packages.storage.sqlite import SQLiteStore
from services import orchestrator_queue as oq
from services import orchestrator_queue_durable as durable
from services import orchestrator_supervisor as sup_mod
from services.orchestrator_queue import OrchestratorQueue
from services.orchestrator_queue_durable import RecordOutcome

KIND = "race_kind"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_QUEUE_DURABLE", "true")  # durability is opt in; these tests cover it on
    # These races only exist on the durable path. Pin it: a control override applied by
    # another test (it writes os.environ directly) must not switch it off mid test.
    monkeypatch.setattr(oq.runs_settings, "orchestrator_queue_durable", lambda: True)
    monkeypatch.setattr(durable, "_REGISTRY", {})
    yield
    control_overrides.apply_overrides({})


def _queue(db: SQLiteStore) -> OrchestratorQueue:
    return OrchestratorQueue(max_concurrent=2, store=RunStore(db), lease=RunLease(db))


def _shared_queues() -> tuple[OrchestratorQueue, OrchestratorQueue]:
    """Two queues over one in memory store and lease: no SQLite worker threads, so the race below
    cannot be starved by background threads another test left running in the same process."""
    store, lease = RunStore(), RunLease()
    return (OrchestratorQueue(max_concurrent=2, store=store, lease=lease),
            OrchestratorQueue(max_concurrent=2, store=store, lease=lease))


async def _drain(*queues: OrchestratorQueue) -> None:
    for _ in range(200):
        if all(q.queue_depth == 0 and q.active_count == 0 for q in queues):
            await asyncio.sleep(0.05)
            return
        await asyncio.sleep(0.02)


async def test_run_finished_between_duplicate_check_and_claim_is_not_run_again():
    calls: list[str] = []

    async def job(run_id: str) -> str:
        calls.append(run_id)
        return "ok"

    durable.register_job_kind(KIND, lambda p, rid: (job, (rid,), {}))
    qa, qb = _shared_queues()
    ledger_b = qb.ledger
    real_dup = ledger_b.is_duplicate
    passed, gate = asyncio.Event(), asyncio.Event()

    async def suspended_dup(run_id: str) -> bool:
        result = await real_dup(run_id)  # False: nothing exists yet
        passed.set()
        await gate.wait()  # B is suspended here while A runs the whole run
        await asyncio.sleep(0.01)
        return result

    ledger_b.is_duplicate = suspended_dup
    task_b = asyncio.create_task(qb.enqueue("R1", job, "R1", durable_job=(KIND, {})))
    await asyncio.wait_for(passed.wait(), 30)
    assert not task_b.done(), "B must be suspended inside the durable duplicate check"
    assert await qa.enqueue("R1", job, "R1", durable_job=(KIND, {})) is True
    await qa.start()
    await _drain(qa)
    await qa.stop()
    assert (await qa._store.get("R1")).state is RunState.SUCCEEDED
    gate.set()
    assert await task_b is False
    await qb.start()
    await _drain(qb)
    await qb.stop()
    assert calls == ["R1"]


async def test_record_outcome_after_other_owner_finished():
    qa, qb = _shared_queues()
    async def job(run_id: str) -> str:
        return "ok"
    await qa.enqueue("R2", job, "R2")
    await qa.start()
    await _drain(qa)
    await qa.stop()
    assert (await qa._store.get("R2")).state is RunState.SUCCEEDED
    # B never saw it: record() itself must refuse a finished run, not only the duplicate check before it.
    assert await qb.ledger.record("R2", None) is RecordOutcome.ALREADY_TERMINAL
    assert await qb.enqueue("R2", job, "R2") is False
    assert "R2" not in qb._claimed


async def test_late_success_of_a_failed_run_is_discarded(tmp_path, monkeypatch):
    db = SQLiteStore(str(tmp_path / "shared.sqlite"))
    q = _queue(db)
    started = asyncio.Event()
    finished_late = asyncio.Event()
    effects: list[str] = []

    async def stubborn(run_id: str) -> str:
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(0.6)  # swallows the cancel, finishes late
            effects.append("late")
            finished_late.set()
            return "late"

    run = SimpleNamespace(run_id="S1", status="running", retry_count=0, error=None, _request=SimpleNamespace())
    orch = SimpleNamespace(execute=stubborn)
    monkeypatch.setattr(oq, "_queue", q)
    real_cancel = q.cancel_active
    monkeypatch.setattr(q, "cancel_active", lambda rid: real_cancel(rid, timeout=0.1))
    await q.enqueue("S1", stubborn, "S1")
    await q.start()
    await asyncio.wait_for(started.wait(), 5)
    await sup_mod.OrchestratorSupervisor()._requeue_stalled(run, orch, 0)
    assert run.status == "failed"
    store = q._store
    assert (await store.get("S1")).state is RunState.FAILED
    # cancel_active frees the slot at once, so wait for the job to finish late, then poll for
    # the discard event: the late result is recorded only after the job returns. Waiting on
    # the job first means a slow runner cannot use up the poll window before the late write.
    await asyncio.wait_for(finished_late.wait(), 30)
    kinds: list[str] = []
    for _ in range(500):
        kinds = [e.kind for e in await store.list_events("S1")]
        if "late_completion_discarded" in kinds:
            break
        await asyncio.sleep(0.02)
    rec = await store.get("S1")
    assert rec.state is RunState.FAILED
    assert "late_completion_discarded" in kinds
    await q.stop()
