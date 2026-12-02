"""Round 2 verifier findings: concurrent enqueue must never run one run_id twice."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from packages.config import control_overrides
from packages.runs.lease import RunLease
from packages.runs.store import RunStore
from services import orchestrator_queue as oq
from services import orchestrator_queue_durable as durable
from services import orchestrator_supervisor as sup_mod
from services import workflow_orchestrator as wo
from services.orchestrator_queue import OrchestratorQueue

KIND = "conc_kind"


class SlowStore(RunStore):
    """Every read suspends, like a real database round trip."""

    async def get(self, run_id):
        await asyncio.sleep(0.01)
        return await super().get(run_id)


class SlowLease(RunLease):
    async def current(self, key):
        await asyncio.sleep(0.01)
        return await super().current(key)

    async def acquire(self, *a, **kw):
        await asyncio.sleep(0.01)
        return await super().acquire(*a, **kw)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_QUEUE_DURABLE", "true")  # durability is opt in; these tests cover it on
    monkeypatch.setattr(durable, "_REGISTRY", {})
    yield
    control_overrides.apply_overrides({})


@pytest.fixture
def calls():
    return []


@pytest.fixture
def job(calls):
    async def fn(run_id: str, text: str = "x") -> str:
        calls.append(run_id)
        await asyncio.sleep(0.05)
        return "ok"

    async def boom(run_id: str, text: str = "x") -> str:
        raise RuntimeError("boom")

    durable.register_job_kind(KIND, lambda p, rid: (fn, (rid, p["text"]), {}))
    fn.boom = boom
    return fn


async def _settle(*queues) -> None:
    for _ in range(200):
        if all(q.queue_depth == 0 and q.active_count == 0 for q in queues):
            await asyncio.sleep(0.05)
            return
        await asyncio.sleep(0.02)


def _spec():
    return (KIND, {"text": "x"})


async def test_concurrent_enqueue_durable_runs_once(job, calls):
    q = OrchestratorQueue(max_concurrent=2, store=SlowStore(), lease=SlowLease())
    res = await asyncio.gather(q.enqueue("A1", job, "A1", durable_job=_spec()),
                               q.enqueue("A1", job, "A1", durable_job=_spec()))
    assert sorted(res) == [False, True]
    assert q.queue_depth == 1
    await q.start()
    await _settle(q)
    await q.stop()
    assert calls.count("A1") == 1


async def test_concurrent_retry_of_failed_run_runs_once(job, calls):
    store, lease = SlowStore(), SlowLease()
    q = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    await q.enqueue("B1", job.boom, "B1", durable_job=_spec())
    await q.start()
    await _settle(q)
    await q.stop()
    q = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    await asyncio.gather(q.enqueue("B1", job, "B1"), q.enqueue("B1", job, "B1"))
    await q.start()
    await _settle(q)
    await q.stop()
    assert calls.count("B1") == 1


async def test_two_processes_cannot_both_claim(job, calls):
    store, lease = SlowStore(), SlowLease()
    q1 = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    q2 = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    res = await asyncio.gather(q1.enqueue("P1", job, "P1", durable_job=_spec()),
                               q2.enqueue("P1", job, "P1", durable_job=_spec()))
    assert sorted(res) == [False, True]
    await q1.start()
    await q2.start()
    await _settle(q1, q2)
    await q1.stop()
    await q2.stop()
    assert calls.count("P1") == 1


async def test_flag_off_duplicate_enqueue_runs_once(monkeypatch, job, calls):
    monkeypatch.setenv("ORCHESTRATOR_QUEUE_DURABLE", "false")
    q = OrchestratorQueue(max_concurrent=2)
    assert q.ledger is None
    assert await q.enqueue("F1", job, "F1") is True
    assert await q.enqueue("F1", job, "F1") is False  # queued
    await q.start()
    await asyncio.sleep(0.02)
    assert q.is_active("F1")
    assert await q.enqueue("F1", job, "F1") is False  # active
    await _settle(q)
    assert await q.enqueue("F1", job, "F1") is True  # finished: old behaviour, runs again
    await _settle(q)
    await q.stop()
    assert calls.count("F1") == 2


# --- supervisor -----------------------------------------------------------------

def _stalled(run_id: str):
    return SimpleNamespace(run_id=run_id, status="running", started_at=None,
                           last_heartbeat=time.time() - 10_000, _request=SimpleNamespace(),
                           retry_count=0, error=None)


async def _supervise(monkeypatch, q, run, execute):
    orch = SimpleNamespace(_runs={run.run_id: run}, execute=execute)
    monkeypatch.setattr(wo, "get_workflow_orchestrator", lambda: orch)
    monkeypatch.setattr(oq, "_queue", q)
    sup = sup_mod.OrchestratorSupervisor()
    for _ in range(2):  # debounce: the second detection acts
        await sup._tick()
    return sup


async def test_duplicate_skip_is_reported_truthfully(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_QUEUE_DURABLE", "false")
    q = OrchestratorQueue(max_concurrent=2)
    run = _stalled("S1")
    async def execute(req, resume_run_id=None):
        await asyncio.sleep(0.05)
    await q.enqueue("S1", execute, run._request, resume_run_id="S1")  # already queued, not yet active
    sup = await _supervise(monkeypatch, q, run, execute)
    assert run.status == "running"
    assert "Auto-requeued" not in (run.error or "")
    assert sup.state.stalled_recovered == 0
    assert q.queue_depth == 1


async def test_hung_cancellable_run_is_cancelled_and_retried(monkeypatch, calls):
    monkeypatch.setenv("ORCHESTRATOR_QUEUE_DURABLE", "false")
    q = OrchestratorQueue(max_concurrent=2)
    run = _stalled("H1")
    hang = asyncio.Event()

    async def execute(req, resume_run_id=None):
        calls.append(resume_run_id)
        if len(calls) == 1:
            await hang.wait()  # hung, but cancellable
    await q.enqueue("H1", execute, run._request, resume_run_id="H1")
    await q.start()
    await asyncio.sleep(0.1)
    sup = await _supervise(monkeypatch, q, run, execute)
    await _settle(q)
    await q.stop()
    assert calls == ["H1", "H1"]  # the retry ran, after the first copy was cancelled
    assert run.status == "queued"
    assert sup.state.stalled_recovered == 1


async def test_hung_uncancellable_run_is_failed_not_duplicated(monkeypatch, calls):
    monkeypatch.setenv("ORCHESTRATOR_QUEUE_DURABLE", "false")
    monkeypatch.setattr(OrchestratorQueue, "cancel_active",
                        _fast_cancel(OrchestratorQueue.cancel_active))
    q = OrchestratorQueue(max_concurrent=2)
    run = _stalled("U1")
    release = asyncio.Event()

    async def execute(req, resume_run_id=None):
        calls.append(resume_run_id)
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass  # swallows cancellation
    await q.enqueue("U1", execute, run._request, resume_run_id="U1")
    await q.start()
    await asyncio.sleep(0.1)
    await _supervise(monkeypatch, q, run, execute)
    assert run.status == "failed"
    assert "could not be cancelled" in run.error
    assert calls == ["U1"]  # no second copy
    release.set()
    await _settle(q)
    await q.stop()


def _fast_cancel(orig):
    async def inner(self, run_id, timeout=2.0):
        return await orig(self, run_id, timeout=0.05)
    return inner
