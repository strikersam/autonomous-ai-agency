"""tests/test_runs_worker.py — the durable composition worker.

Two workers share one SQLite file (two connections, standing in for two processes):
only one may own a root at a time, a worker whose lease was taken over can no longer
write, an abandoned root is recovered and resumed without re-running finished steps,
approval waits and provider waits hold no worker, and cancel / deadline / dead letter
are enforced without any model call.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from packages.runs.composition import (ChildJob, ChildOutcome, CompositionSpec, RetryLater, Step)
from packages.runs.lease import RunLease, run_lease_key
from packages.runs.models import RunState
from packages.runs.operations import OperationLedger
from packages.runs.store import FencedOut, RunStore
from packages.runs.worker import CompositionWorker, register_workflow
from tests._runs_backends import open_pair

CALLS: list[str] = []
GATE: dict[str, asyncio.Event] = {}
PROVIDER_DOWN = {"value": False}


def _factory(store, data):
    steps = [Step(key="plan", title="plan"), Step(key="work", title="work")]
    if data.get("approval"):
        steps.append(Step(key="approve", title="approve", kind="approval"))
        steps.append(Step(key="publish", title="publish"))
    spec = CompositionSpec(name="test.flow", steps=steps,
                           deadline_s=data.get("deadline_s"))

    async def execute(job: ChildJob) -> ChildOutcome:
        CALLS.append(job.step.key)
        if job.step.key == "work" and PROVIDER_DOWN["value"]:
            raise RetryLater("no allowed model provider", retry_after_s=5)
        gate = GATE.get(job.step.key)
        if gate is not None:
            await gate.wait()
        return ChildOutcome(success=True, output={"step": job.step.key})

    return spec, execute


register_workflow("test.flow", _factory)


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


async def _approve(store, run_id, step="approve", approve=True):
    """Decide the open approval the worker requested, the way the API does."""
    from packages.runs import composition_approvals

    [pending] = await composition_approvals.pending(store, run_id)
    assert pending.target["step"] == step
    await composition_approvals.decide(store, run_id, pending.approval_id, approve, "operator:test")


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")  # off: see the test that says so
    CALLS.clear()
    GATE.clear()
    PROVIDER_DOWN["value"] = False
    yield


@pytest.fixture
async def pair(tmp_path: Path):
    async with open_pair("sqlite", tmp_path) as (a, b):
        yield RunStore(a), RunStore(b), a, b


def _worker(store, db, wid, clock, ttl=30.0):
    return CompositionWorker(store, lease=RunLease(db), worker_id=wid, ttl_s=ttl, renew_s=10,
                             clock=clock)


@pytest.mark.asyncio
async def test_a_queued_root_runs_to_success_and_releases_its_lease(pair):
    s1, _, d1, _ = pair
    w = _worker(s1, d1, "w1", Clock())
    run = await w.submit("test.flow")
    report = await w.tick()
    assert report.outcomes[run.run_id] == "succeeded"
    assert CALLS == ["plan", "work"]
    lease = await RunLease(d1).current(run_lease_key(run.run_id))
    assert lease["holder"] == ""
    assert (await s1.get(run.run_id)).lease_owner is None


@pytest.mark.asyncio
async def test_idempotent_submission_returns_the_same_run(pair):
    s1, _, d1, _ = pair
    w = _worker(s1, d1, "w1", Clock())
    a = await w.submit("test.flow", idempotency_key="k1")
    b = await w.submit("test.flow", idempotency_key="k1")
    assert a.run_id == b.run_id


@pytest.mark.asyncio
async def test_two_workers_never_own_the_same_root(pair):
    s1, s2, d1, d2 = pair
    clock = Clock()
    w1, w2 = _worker(s1, d1, "w1", clock), _worker(s2, d2, "w2", clock)
    run = await w1.submit("test.flow")
    GATE["work"] = asyncio.Event()
    first = asyncio.create_task(w1.tick())
    for _ in range(200):
        if "work" in CALLS:
            break
        await asyncio.sleep(0.01)
    second = await w2.tick()  # the root is in flight under w1's live lease
    assert run.run_id not in second.ran and CALLS.count("plan") == 1
    GATE["work"].set()
    assert (await first).outcomes[run.run_id] == "succeeded"


@pytest.mark.asyncio
async def test_a_stale_worker_is_fenced_out_after_a_takeover(pair):
    s1, s2, d1, d2 = pair
    clock = Clock()
    w1, w2 = _worker(s1, d1, "w1", clock), _worker(s2, d2, "w2", clock)
    run = await w1.submit("test.flow")
    old = await w1._claim(await s1.get(run.run_id))
    clock.now += 31  # w1 stopped renewing: its lease expired
    new = await w2._claim(await s2.get(run.run_id))
    assert new is not None and new > old
    assert not await s1.update(run.run_id, {"phase": "stale write"}, token=old)
    with pytest.raises(FencedOut):
        await OperationLedger(s1).begin(run.run_id, "git_push", {"ref": "main"}, {}, old, 5,
                                        lease_remaining_s=60)


@pytest.mark.asyncio
async def test_an_abandoned_root_is_recovered_and_finished_steps_are_not_rerun(pair):
    s1, s2, d1, d2 = pair
    clock = Clock()
    w1, w2 = _worker(s1, d1, "w1", clock), _worker(s2, d2, "w2", clock)
    run = await w1.submit("test.flow")
    GATE["work"] = asyncio.Event()
    crashed = asyncio.create_task(w1.tick())
    for _ in range(200):
        if "work" in CALLS:
            break
        await asyncio.sleep(0.01)
    crashed.cancel()  # the process died mid step: nothing settles, the lease is not released
    await asyncio.gather(crashed, return_exceptions=True)
    await s1.update(run.run_id, {"state": "running"})  # as the crash left it
    await RunLease(d1)._table.compare_and_set(run_lease_key(run.run_id), {}, {"holder": "w1",
                                              "expires_at": clock.now + 30})
    GATE.pop("work")
    assert await w2.runnable(await s2.get(run.run_id)) is None  # lease still live
    clock.now += 31
    report = await w2.tick()
    assert run.run_id in report.recovered
    assert report.outcomes[run.run_id] == "succeeded"
    assert CALLS == ["plan", "work", "work"]  # plan was reused from its record
    final = await s2.get(run.run_id)
    assert final.attempt == 2 and final.recovery_history[-1]["from_worker"] == "w1"


@pytest.mark.asyncio
async def test_an_approval_wait_holds_no_worker_and_resumes_after_a_decision(pair):
    from packages.runs.composer import Composer

    s1, _, d1, _ = pair
    w = _worker(s1, d1, "w1", Clock())
    run = await w.submit("test.flow", {"approval": True})
    assert (await w.tick()).outcomes[run.run_id] == "waiting_for_approval"
    parked = await s1.get(run.run_id)
    assert parked.waiting_reason == "approval:approve"
    assert (await RunLease(d1).current(run_lease_key(run.run_id)))["holder"] == ""
    assert (await w.tick()).ran == []  # nothing to do until someone decides
    await _approve(s1, run.run_id)
    assert (await w.tick()).outcomes[run.run_id] == "succeeded"
    assert CALLS == ["plan", "work", "publish"]


@pytest.mark.asyncio
async def test_no_provider_parks_the_root_in_retrying_and_it_resumes_later(pair):
    s1, _, d1, _ = pair
    clock = Clock()
    w = _worker(s1, d1, "w1", clock)
    run = await w.submit("test.flow")
    PROVIDER_DOWN["value"] = True
    assert (await w.tick()).outcomes[run.run_id] == "retrying"
    waiting = await s1.get(run.run_id)
    assert waiting.waiting_reason == "waiting_for_provider" and waiting.not_before > clock.now
    assert (await w.tick()).ran == []  # backoff not over: no model call is made
    PROVIDER_DOWN["value"] = False
    clock.now = waiting.not_before + 1
    assert (await w.tick()).outcomes[run.run_id] == "succeeded"
    assert CALLS == ["plan", "work", "work"]


@pytest.mark.asyncio
async def test_cancel_and_deadline_are_enforced_on_resting_roots(pair):
    s1, _, d1, _ = pair
    clock = Clock()
    w = _worker(s1, d1, "w1", clock)
    a = await w.submit("test.flow", {"approval": True})
    await w.tick()
    await s1.update(a.run_id, {"cancel_requested": True})
    b = await w.submit("test.flow", {"deadline_s": 10})
    clock.now += 11
    report = await w.tick()
    assert report.outcomes == {a.run_id: "cancelled", b.run_id: "timed_out"}


@pytest.mark.asyncio
async def test_a_root_recovered_too_often_is_dead_lettered(pair, monkeypatch):
    monkeypatch.setenv("RUNS_MAX_ATTEMPTS", "2")
    s1, _, d1, _ = pair
    clock = Clock()
    w = _worker(s1, d1, "w2", clock)
    run = await w.submit("test.flow")
    await s1.update(run.run_id, {"state": "running", "attempt": 2})
    report = await w.tick()
    assert report.dead_lettered == [run.run_id]
    assert (await s1.get(run.run_id)).state is RunState.DEAD_LETTER


@pytest.mark.asyncio
async def test_an_uncertain_side_effect_parks_the_root_for_a_person(pair):
    s1, _, d1, _ = pair
    clock = Clock()
    w = _worker(s1, d1, "w2", clock)
    run = await w.submit("test.flow")
    # A dead worker held token 1 through the real lease, which has since expired.
    dead = await w.lease.acquire(run_lease_key(run.run_id), "dead-worker", 1.0, run.run_id,
                                 now=clock.now - 3600)
    await s1.update(run.run_id, {"state": "running", "lease_token": dead})
    await OperationLedger(s1).begin(run.run_id, "send_email", {"to": "x"}, {}, dead, 600,
                                    lease_remaining_s=900, now=clock.now)
    report = await w.tick()
    assert report.parked == [run.run_id]
    parked = await s1.get(run.run_id)
    assert parked.state is RunState.WAITING_FOR_APPROVAL
    assert parked.waiting_reason == "uncertain_side_effect"


@pytest.mark.asyncio
async def test_a_paused_or_draining_worker_claims_nothing(pair):
    s1, _, d1, _ = pair
    w = _worker(s1, d1, "w1", Clock())
    await w.submit("test.flow")
    w.paused = True
    assert (await w.tick()).ran == []
    w.paused, w.draining = False, True
    assert (await w.tick()).ran == []


@pytest.mark.asyncio
async def test_dispatch_payload_never_carries_a_credential(pair):
    s1, _, d1, _ = pair
    w = _worker(s1, d1, "w1", Clock())
    run = await w.submit("test.flow", {"note": "token ghp_abcdefghijklmnopqrstuvwxyz0123456789",
                                       "api_key": "sk-live-1234567890abcdef"})
    stored = (await s1.get(run.run_id)).dispatch
    text = str(stored)
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in text
    assert "sk-live-1234567890abcdef" not in text


@pytest.mark.asyncio
async def test_with_recovery_off_an_abandoned_root_is_left_as_it_is(pair, monkeypatch):
    s1, s2, d1, d2 = pair
    clock = Clock()
    w2 = _worker(s2, d2, "w2", clock)
    run = await w2.submit("test.flow")
    await s1.update(run.run_id, {"state": "running", "lease_owner": "w1"})
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "false")
    assert await w2.runnable(await s2.get(run.run_id)) is None
    assert (await w2.tick()).ran == []
    assert (await s2.get(run.run_id)).state.value == "running"
