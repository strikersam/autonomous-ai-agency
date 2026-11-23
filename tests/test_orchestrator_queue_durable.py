"""Durable orchestrator queue: queued intent survives a restart (services/orchestrator_queue_durable.py).

A "restart" is a new ``OrchestratorQueue`` over the same ``RunStore`` and ``RunLease``.
"""
from __future__ import annotations

import asyncio

import pytest

from packages.config import control_overrides
from packages.runs.lease import RunLease, run_lease_key
from packages.runs.models import RunState
from packages.runs.store import RunStore
from services import orchestrator_queue_durable as durable
from services.orchestrator_queue import OrchestratorQueue

KIND = "test_kind"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_QUEUE_DURABLE", "true")  # durability is opt in; these tests cover it on
    monkeypatch.setattr(durable, "_REGISTRY", {})
    yield
    control_overrides.apply_overrides({})


@pytest.fixture
def shared():
    return RunStore(), RunLease()


class _Calls(list):
    async def rec(self, *args):
        self.append(args[0] if len(args) == 1 else args)


@pytest.fixture
def calls():
    return _Calls()


@pytest.fixture(autouse=True)
def _kind(calls):
    async def fn(run_id: str, text: str) -> str:
        calls.append((run_id, text))
        return "ok"

    durable.register_job_kind(KIND, lambda payload, run_id: (fn, (run_id, payload["text"]), {}))
    return fn


def _queue(shared, max_concurrent: int = 2) -> OrchestratorQueue:
    store, lease = shared
    return OrchestratorQueue(max_concurrent=max_concurrent, store=store, lease=lease)


async def _settle(queue: OrchestratorQueue) -> None:
    for _ in range(100):
        if queue.queue_depth == 0 and queue.active_count == 0:
            await asyncio.sleep(0.05)
            return
        await asyncio.sleep(0.02)


async def test_enqueue_writes_a_queued_record_with_redacted_dispatch(shared, calls):
    store, _ = shared
    q = _queue(shared)
    secret = "sk-" + "a" * 40
    await q.enqueue("r1", calls.rec, durable_job=(KIND, {"text": f"hello {secret}", "user_id": "u1"}))
    rec = await store.get("r1")
    assert rec.state is RunState.QUEUED
    assert rec.dispatch["kind"] == KIND
    assert secret not in str(rec.dispatch)
    assert rec.owner_id == "u1"


async def test_restart_redispatches_a_queued_entry_exactly_once(shared, calls):
    store, _ = shared
    q1 = _queue(shared)
    await q1.enqueue("r1", calls.rec, durable_job=(KIND, {"text": "work"}))
    await q1.stop()  # the process goes away; the queued entry was never run

    q2 = _queue(shared)
    await q2.start()
    await _settle(q2)
    await q2.stop()
    assert calls == [("r1", "work")]
    assert (await store.get("r1")).state is RunState.SUCCEEDED

    q3 = _queue(shared)  # a second restart finds nothing left to do
    assert await q3.reconcile() == []
    await q3.start()
    await _settle(q3)
    await q3.stop()
    assert calls == [("r1", "work")]


async def test_two_concurrent_restarts_redispatch_once(shared, calls):
    q1 = _queue(shared)
    await q1.enqueue("r1", calls.rec, durable_job=(KIND, {"text": "work"}))
    await q1.stop()

    q2, q3 = _queue(shared), _queue(shared)
    got = await asyncio.gather(q2.reconcile(), q3.reconcile())
    assert sorted(len(g) for g in got) == [0, 1]
    await q2.start()
    await q3.start()
    await _settle(q2)
    await _settle(q3)
    await q2.stop()
    await q3.stop()
    assert calls == [("r1", "work")]


async def test_an_entry_owned_by_a_live_process_is_not_taken(shared, calls):
    q1 = _queue(shared)
    await q1.enqueue("r1", calls.rec, durable_job=(KIND, {"text": "work"}))
    q2 = _queue(shared)  # q1 still holds the lease: it is alive
    assert await q2.reconcile() == []
    assert calls == []


async def test_an_orphaned_running_entry_is_redispatched_after_its_lease_is_gone(shared, calls):
    store, lease = shared
    gate = asyncio.Event()

    async def hang() -> None:
        await gate.wait()

    q1 = _queue(shared)
    await q1.enqueue("r1", hang, durable_job=(KIND, {"text": "work"}))
    await q1.start()
    for _ in range(100):
        if (await store.get("r1")).state is RunState.RUNNING:
            break
        await asyncio.sleep(0.02)
    assert (await store.get("r1")).state is RunState.RUNNING
    # Crash: the process dies without settling the record; its lease is no longer held.
    q1._drain_task.cancel()
    await lease.release(run_lease_key("r1"), q1.ledger.holder)

    q2 = _queue(shared)
    assert await q2.reconcile() == ["r1"]
    await q2.start()
    await _settle(q2)
    await q2.stop()
    assert calls == [("r1", "work")]
    rec = await store.get("r1")
    assert rec.state is RunState.SUCCEEDED and rec.attempt == 2
    for t in q1._active.values():
        t.cancel()


async def test_completed_and_failed_entries_are_not_rerun(shared, calls):
    store, _ = shared

    async def boom() -> None:
        raise RuntimeError("nope")

    q1 = _queue(shared)
    await q1.start()
    await q1.enqueue("ok", calls.rec, "x", durable_job=(KIND, {"text": "t"}))
    await q1.enqueue("bad", boom, durable_job=(KIND, {"text": "t"}))
    await _settle(q1)
    await q1.stop()
    assert (await store.get("ok")).state is RunState.SUCCEEDED
    bad = await store.get("bad")
    assert bad.state is RunState.FAILED and "RuntimeError" in bad.failure_reason

    q2 = _queue(shared)
    assert await q2.reconcile() == []
    assert calls == ["x"]


async def test_an_entry_that_cannot_be_described_is_marked_lost_not_dropped(shared, calls):
    store, _ = shared
    q1 = _queue(shared)
    await q1.enqueue("opaque", calls.rec)  # no durable_job: a bare callable
    await q1.enqueue("unknown", calls.rec, durable_job=("no_such_kind", {}))
    await q1.stop()

    q2 = _queue(shared)
    assert await q2.reconcile() == []
    for run_id in ("opaque", "unknown"):
        rec = await store.get(run_id)
        assert rec.state is RunState.FAILED
        assert rec.failure_reason == "lost_on_restart"
        events = await store.list_events(run_id)
        assert any(e.kind == "lost_on_restart" for e in events)
    assert calls == []


async def test_a_run_that_keeps_crashing_stops_after_the_attempt_cap(shared, calls, monkeypatch):
    store, lease = shared
    monkeypatch.setenv("RUNS_MAX_ATTEMPTS", "2")
    q = _queue(shared)
    await q.enqueue("r1", calls.rec, durable_job=(KIND, {"text": "w"}))
    await q.stop()
    await store.update("r1", {"state": RunState.RUNNING, "attempt": 2})
    q2 = _queue(shared)
    assert await q2.reconcile() == []
    rec = await store.get("r1")
    assert rec.state is RunState.FAILED and rec.failure_reason == "redispatch_attempts_exhausted"


async def test_flag_off_is_the_old_in_memory_queue(shared, calls):
    store, _ = shared
    control_overrides.apply_overrides({"ORCHESTRATOR_QUEUE_DURABLE": "false"})
    q1 = _queue(shared)
    await q1.start()
    await q1.enqueue("r1", calls.rec, "x", durable_job=(KIND, {"text": "t"}))
    await _settle(q1)
    await q1.stop()
    assert calls == ["x"]  # still runs
    assert await store.get("r1") is None  # but nothing was recorded
    q2 = _queue(shared)
    assert await q2.reconcile() == []


async def test_supervisor_registers_the_workflow_job_and_rebuilds_the_request(monkeypatch):
    from services import orchestrator_supervisor as sup
    from services.workflow_orchestrator import ExecutionRequest

    monkeypatch.setattr(durable, "_REGISTRY", {})
    sup.register_queue_jobs()
    req = ExecutionRequest(request="do it", user_id="u1", github_token="ghp_" + "x" * 36)
    kind, payload = sup.workflow_execute_job(req)
    assert "github_token" not in payload
    seen = {}

    class Orch:
        async def load_checkpointed_run(self, run_id):
            seen["loaded"] = run_id

        async def execute(self, r, resume_run_id=None):
            seen["r"], seen["id"] = r, resume_run_id

    monkeypatch.setattr(sup.OrchestratorSupervisor, "_get_orchestrator", staticmethod(lambda: Orch()))
    fn, args, kwargs = durable.build_job(kind, payload, "run_9")
    await fn(*args, **kwargs)
    assert seen["r"].request == "do it" and seen["id"] == "run_9"
