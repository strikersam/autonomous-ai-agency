"""tests/test_runs_fleet_and_approvals.py — fleet control and bound approvals for compositions.

Two workers share one SQLite file. A fleet pause written through one connection stops
the other worker from claiming; drain ends a worker's loop; the kill switch stops
claims; an unreadable control document pauses (fails closed). An approval resumes a
parked composition only for the action it was given for: a bare ``approval_granted``
event is not enough, and an approval whose inputs changed is reported stale and a new
one is requested.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from packages.runs import composition_approvals
from packages.runs.composer import Composer
from packages.runs.fleet import WorkerFleet
from packages.runs.lease import RunLease
from packages.runs.store import RunStore
from packages.runs.worker import CompositionWorker
from tests import test_runs_worker as base  # registers test.flow
from tests._runs_backends import open_pair


@pytest.fixture
async def pair(tmp_path: Path):
    async with open_pair("sqlite", tmp_path) as (a, b):
        yield RunStore(a), RunStore(b), a, b


def _worker(store, db, wid):
    return CompositionWorker(store, lease=RunLease(db), worker_id=wid, ttl_s=30, renew_s=10,
                             clock=base.Clock())


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    base.CALLS.clear()
    base.GATE.clear()
    base.PROVIDER_DOWN["value"] = False
    monkeypatch.setattr("packages.runs.fleet._last_sync", {"at": float("inf")})  # no DB sync
    monkeypatch.delenv("AGENCY_KILL_SWITCH", raising=False)


@pytest.mark.asyncio
async def test_a_fleet_pause_from_one_process_stops_claims_in_another(pair):
    s1, s2, d1, d2 = pair
    w2 = _worker(s2, d2, "w2")
    run = await w2.submit("test.flow")
    await WorkerFleet(s1).command("pause", "operator:test")
    assert (await w2.tick()).ran == []
    assert (await s2.get(run.run_id)).state.value == "queued"
    view = await WorkerFleet(s1).view()
    assert view.paused and [w.state for w in view.workers] == ["paused"]
    await WorkerFleet(s1).command("resume", "operator:test")
    assert (await w2.tick()).outcomes[run.run_id] == "succeeded"


@pytest.mark.asyncio
async def test_drain_ends_the_loop_and_a_per_worker_pause_spares_the_rest(pair):
    s1, s2, d1, d2 = pair
    w1, w2 = _worker(s1, d1, "w1"), _worker(s2, d2, "w2")
    await w1.tick(), await w2.tick()  # both register
    await WorkerFleet(s1).command("pause", "operator:test", worker_id="w1")
    run = await w2.submit("test.flow")
    assert (await w1.tick()).ran == []
    assert (await w2.tick()).outcomes[run.run_id] == "succeeded"
    await WorkerFleet(s1).command("drain", "operator:test", worker_id="w2")
    await asyncio.wait_for(w2.run_forever(asyncio.Event(), poll_s=0.01), 5)  # returns by itself
    assert w2.drained
    states = {w.worker_id: w.state for w in (await WorkerFleet(s1).view()).workers}
    assert states == {"w1": "paused", "w2": "drained"}
    with pytest.raises(KeyError):
        await WorkerFleet(s1).command("pause", "operator:test", worker_id="nobody")


@pytest.mark.asyncio
async def test_the_kill_switch_stops_claims(pair, monkeypatch):
    s1, _, d1, _ = pair
    w = _worker(s1, d1, "w1")
    run = await w.submit("test.flow")
    monkeypatch.setenv("AGENCY_KILL_SWITCH", "true")
    assert (await w.tick()).ran == []
    monkeypatch.delenv("AGENCY_KILL_SWITCH")
    assert (await w.tick()).outcomes[run.run_id] == "succeeded"


@pytest.mark.asyncio
async def test_an_unreadable_control_document_pauses(pair, monkeypatch):
    s1, _, d1, _ = pair
    w = _worker(s1, d1, "w1")
    await w.submit("test.flow")

    async def broken(*_a, **_k):
        raise RuntimeError("store down")

    monkeypatch.setattr(w.fleet._table, "get", broken)
    assert (await w.tick()).ran == []


@pytest.mark.asyncio
async def test_a_bare_granted_event_does_not_resume_a_bound_approval(pair):
    s1, _, d1, _ = pair
    w = _worker(s1, d1, "w1")
    run = await w.submit("test.flow", {"approval": True})
    await w.tick()
    assert len(await composition_approvals.pending(s1, run.run_id)) == 1
    await Composer(s1).approve(run.run_id, "approve", actor="someone")  # no approval record
    assert (await w.tick()).ran == []
    assert "publish" not in base.CALLS


@pytest.mark.asyncio
async def test_an_approval_for_other_inputs_is_stale_and_a_new_one_is_requested(pair):
    s1, _, d1, _ = pair
    w = _worker(s1, d1, "w1")
    run = await w.submit("test.flow", {"approval": True})
    await w.tick()
    [first] = await composition_approvals.pending(s1, run.run_id)
    await composition_approvals.decide(s1, run.run_id, first.approval_id, True, "operator:test")
    work = next(c for c in await s1.list(parent_run_id=run.run_id) if c.phase == "step:work")
    different = {"state": "succeeded", "output": {"step": "different"}}
    await s1.update(work.run_id, {"step_result": different})  # the fenced result field
    await s1.append_event(work.run_id, "step_result", different)
    assert (await w.tick()).ran == []  # the approved action is not the current one
    kinds = [e.kind for e in await s1.list_events(run.run_id, limit=1000)]
    assert "approval_stale" in kinds
    [second] = await composition_approvals.pending(s1, run.run_id)
    assert second.approval_id != first.approval_id
    await composition_approvals.decide(s1, run.run_id, second.approval_id, True, "operator:test")
    assert (await w.tick()).outcomes[run.run_id] == "succeeded"


@pytest.mark.asyncio
async def test_a_denial_ends_the_composition_without_running_the_gated_step(pair):
    s1, _, d1, _ = pair
    w = _worker(s1, d1, "w1")
    run = await w.submit("test.flow", {"approval": True})
    await w.tick()
    [req] = await composition_approvals.pending(s1, run.run_id)
    await composition_approvals.decide(s1, run.run_id, req.approval_id, False, "operator:test")
    outcome = (await w.tick()).outcomes[run.run_id]
    assert outcome != "succeeded" and "publish" not in base.CALLS


@pytest.mark.asyncio
async def test_deciding_an_approval_of_another_run_is_refused(pair):
    s1, _, d1, _ = pair
    w = _worker(s1, d1, "w1")
    a = await w.submit("test.flow", {"approval": True})
    b = await w.submit("test.flow", {"approval": True})
    await w.tick()
    [req] = await composition_approvals.pending(s1, a.run_id)
    with pytest.raises(KeyError):
        await composition_approvals.decide(s1, b.run_id, req.approval_id, True, "operator:test")


@pytest.mark.asyncio
async def test_the_background_worker_starts_only_when_switched_on(monkeypatch):
    from packages.runs.store import RunStore as Store, set_run_store
    from services import background

    monkeypatch.delenv("RUNS_COMPOSITION_WORKER_ENABLED", raising=False)
    assert background._start_composition_worker() is None
    set_run_store(Store())
    monkeypatch.setenv("RUNS_COMPOSITION_WORKER_ENABLED", "true")
    task = background._start_composition_worker()
    try:
        assert task is not None and task.get_name() == "composition-worker"
        await asyncio.sleep(0.05)
        assert not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        set_run_store(None)
