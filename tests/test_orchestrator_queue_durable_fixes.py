"""Verifier findings on the durable orchestrator queue: restore path, double dispatch, hard crash."""
from __future__ import annotations

import asyncio
import time

import pytest

from packages.config import control_overrides
from packages.runs.lease import RunLease, run_lease_key
from packages.runs.models import RunState
from packages.runs.store import RunStore
from services import orchestrator_queue_durable as durable
from services.orchestrator_queue import OrchestratorQueue

KIND = "fix_kind"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_QUEUE_DURABLE", "true")  # durability is opt in; these tests cover it on
    monkeypatch.setattr(durable, "_REGISTRY", {})
    yield
    control_overrides.apply_overrides({})


@pytest.fixture
def shared():
    return RunStore(), RunLease()


@pytest.fixture
def calls():
    return []


@pytest.fixture
def job(calls):
    gate = asyncio.Event()

    async def fn(run_id: str, text: str) -> str:
        calls.append(run_id)
        await gate.wait()
        return "ok"

    durable.register_job_kind(KIND, lambda p, rid: (fn, (rid, p["text"]), {}))
    fn.gate = gate
    return fn


def _queue(shared) -> OrchestratorQueue:
    return OrchestratorQueue(max_concurrent=2, store=shared[0], lease=shared[1])


async def _settle(*queues) -> None:
    for _ in range(100):
        if all(q.queue_depth == 0 and q.active_count == 0 for q in queues):
            await asyncio.sleep(0.05)
            return
        await asyncio.sleep(0.02)


async def _noop(*_a) -> None:
    return None


async def test_enqueue_without_a_job_keeps_the_stored_dispatch(shared, calls, job):
    q1 = _queue(shared)
    await q1.enqueue("w1", _noop, durable_job=(KIND, {"text": "x"}))
    await q1.stop()
    q2 = _queue(shared)
    await q2.enqueue("w1", _noop)  # checkpoint restore path: no durable_job
    assert (await shared[0].get("w1")).dispatch["kind"] == KIND
    await q2.stop()
    job.gate.set()
    q3 = _queue(shared)
    await q3.start()
    await _settle(q3)
    await q3.stop()
    assert calls == ["w1"]
    assert (await shared[0].get("w1")).state is RunState.SUCCEEDED


async def test_enqueue_of_a_run_the_restart_already_dispatched_runs_once(shared, calls, job):
    q1 = _queue(shared)
    await q1.enqueue("w2", _noop, durable_job=(KIND, {"text": "x"}))
    await q1.stop()
    q2 = _queue(shared)
    await q2.start()
    await asyncio.sleep(0.1)
    await q2.enqueue("w2", job, "w2", "x")
    await asyncio.sleep(0.1)
    job.gate.set()
    await _settle(q2)
    await q2.stop()
    assert calls == ["w2"]


async def test_enqueue_of_a_completed_run_does_not_rerun_it(shared, calls, job):
    job.gate.set()
    q = _queue(shared)
    await q.enqueue("w3", job, "w3", "x", durable_job=(KIND, {"text": "x"}))
    await q.start()
    await _settle(q)
    await q.enqueue("w3", job, "w3", "x")
    await _settle(q)
    await q.stop()
    assert calls == ["w3"]


async def test_enqueue_of_a_run_queued_here_is_not_queued_twice(shared, calls, job):
    q = _queue(shared)
    await q.enqueue("w4", job, "w4", "x", durable_job=(KIND, {"text": "x"}))
    await q.enqueue("w4", job, "w4", "x")
    assert q.queue_depth == 1


async def test_enqueue_of_a_run_a_live_process_owns_is_skipped(shared, calls, job):
    q1 = _queue(shared)
    await q1.enqueue("w5", job, "w5", "x", durable_job=(KIND, {"text": "x"}))
    q2 = _queue(shared)
    await q2.enqueue("w5", job, "w5", "x")
    assert q2.queue_depth == 0


async def test_hard_crash_redispatches_once_after_the_lease_expires(shared, calls, job, monkeypatch):
    monkeypatch.setenv("RUNS_LEASE_TTL_SEC", "10")
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    q1 = _queue(shared)
    await q1.enqueue("c1", _noop, durable_job=(KIND, {"text": "x"}))
    # hard crash: no stop(), leases stay held
    assert await shared[1].current(run_lease_key("c1")) is not None

    clock[0] += 5  # before expiry
    q2 = _queue(shared)
    await q2.start()
    await asyncio.sleep(0.1)
    assert calls == []
    await q2.stop()

    clock[0] += 10  # past the TTL
    q3 = _queue(shared)
    await q3.start()
    await asyncio.sleep(0.1)
    job.gate.set()
    await _settle(q3)
    q4 = _queue(shared)
    await q4.start()
    await _settle(q4)
    await q3.stop()
    await q4.stop()
    assert calls == ["c1"]
    assert (await shared[0].get("c1")).state is RunState.SUCCEEDED


def test_handle_stalled_stays_under_the_function_length_limit():
    import ast
    from pathlib import Path

    tree = ast.parse(Path("services/orchestrator_supervisor.py").read_text())
    node = next(n for n in ast.walk(tree) if getattr(n, "name", "") == "_handle_stalled")
    assert node.end_lineno - node.lineno + 1 <= 50
