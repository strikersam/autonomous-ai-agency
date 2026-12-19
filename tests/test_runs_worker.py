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


@pytest.fixture(params=["sqlite", pytest.param("mongo_live", marks=pytest.mark.live)])
async def pair(request, tmp_path: Path):
    """Two processes' handles on one store: SQLite, and a real MongoDB when one answers (B7)."""
    async with open_pair(request.param, tmp_path) as (a, b):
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
    # Before the operation's deadline the dead holder may still be inside the call:
    # recovery waits for the deadline instead of asking a person (B10).
    report = await w.tick()
    assert report.parked == []
    waiting = await s1.get(run.run_id)
    assert waiting.state is RunState.RECOVERING and waiting.not_before > clock.now
    assert (await w.tick()).parked == []  # nothing is claimed before not_before
    # After it, no reconciler can tell whether the email went out: park for a person.
    clock.now = waiting.not_before + 1
    report = await w.tick()
    assert report.parked == [run.run_id]
    parked = await s1.get(run.run_id)
    assert parked.state is RunState.WAITING_FOR_APPROVAL
    assert parked.waiting_reason == "uncertain_side_effect"


@pytest.mark.asyncio
async def test_an_operation_confirmed_after_its_deadline_is_committed_not_repeated(pair):
    """B10: the deferred recovery reconciles again at the deadline and resumes the run."""
    from packages.runs.operations import DONE, register_reconciler, unregister_reconciler

    s1, _, d1, _ = pair
    clock = Clock()
    w = _worker(s1, d1, "w2", clock)
    run = await w.submit("test.flow")
    dead = await w.lease.acquire(run_lease_key(run.run_id), "dead-worker", 1.0, run.run_id,
                                 now=clock.now - 3600)
    await s1.update(run.run_id, {"state": "running", "lease_token": dead})
    op = await OperationLedger(s1).begin(run.run_id, "publish_probe", {"to": "x"}, {}, dead, 600,
                                         lease_remaining_s=900, now=clock.now)
    asked: list[str] = []

    def landed(record):
        asked.append(record.op_id)
        return DONE

    register_reconciler("publish_probe", landed)
    try:
        assert (await w.tick()).parked == []
        assert asked == []  # too early: the reconciler is not asked yet
        clock.now = (await s1.get(run.run_id)).not_before + 1
        report = await w.tick()
        assert asked == [op.op_id] and report.parked == [] and run.run_id in report.recovered
        [settled] = await OperationLedger(s1).list(run.run_id)
        assert settled.state.value == "committed"
        events = [e.kind for e in await s1.list_events(run.run_id, limit=1000)]
        assert "recovery_deferred" in events and "run_recovered" in events
    finally:
        unregister_reconciler("publish_probe")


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


async def _park_on_unknown_op(pair, tool: str):
    """A dead holder left *tool* executing; the worker defers, then parks after its deadline."""
    s1, _, d1, _ = pair
    clock = Clock()
    w = _worker(s1, d1, "w2", clock)
    run = await w.submit("test.flow")
    dead = await w.lease.acquire(run_lease_key(run.run_id), "dead-worker", 1.0, run.run_id,
                                 now=clock.now - 3600)
    await s1.update(run.run_id, {"state": "running", "lease_token": dead})
    op = await OperationLedger(s1).begin(run.run_id, tool, {"to": "x"}, {}, dead, 600,
                                         lease_remaining_s=900, now=clock.now)
    await w.tick()
    clock.now = (await s1.get(run.run_id)).not_before + 1
    assert (await w.tick()).parked == [run.run_id]
    return s1, w, clock, run, op


@pytest.mark.asyncio
async def test_a_parked_run_resumes_only_after_a_person_resolves_its_operation(pair):
    """B9: happened=True commits the operation and the root runs on; nothing else resumes it."""
    from packages.runs.operation_resolution import ResolveRefused, resolve_operation

    s1, w, clock, run, op = await _park_on_unknown_op(pair, "send_email")
    assert (await w.tick()).ran == []  # still parked: nobody has answered
    # No reconciler reported "not done", so "did not happen" is refused (the old call
    # may still complete remotely, even though its deadline and lease have passed).
    with pytest.raises(ResolveRefused):
        await resolve_operation(s1, run.run_id, op.op_id, False, "operator")
    await resolve_operation(s1, run.run_id, op.op_id, True, "operator", "saw it in the outbox")
    [settled] = await OperationLedger(s1).list(run.run_id)
    assert settled.state.value == "committed" and settled.resolver == "operator"
    report = await w.tick()
    assert report.ran == [run.run_id]
    assert (await s1.get(run.run_id)).state is RunState.SUCCEEDED
    with pytest.raises(ResolveRefused):  # settled operations cannot be resolved again
        await resolve_operation(s1, run.run_id, op.op_id, True, "operator")


@pytest.mark.asyncio
async def test_not_happened_is_accepted_only_after_a_reconciler_read_the_remote_side(pair):
    """B9: a non repeat-safe reconciler's "not done" parks the run but allows happened=False."""
    from packages.runs.operation_resolution import resolve_operation
    from packages.runs.operations import NOT_DONE, register_reconciler, unregister_reconciler

    register_reconciler("probe_mail", lambda record: NOT_DONE)  # not declared repeat_safe
    try:
        s1, w, clock, run, op = await _park_on_unknown_op(pair, "probe_mail")
    finally:
        unregister_reconciler("probe_mail")
    [parked_op] = await OperationLedger(s1).list(run.run_id)
    assert parked_op.remote_not_done_at is not None
    await resolve_operation(s1, run.run_id, op.op_id, False, "operator")
    [settled] = await OperationLedger(s1).list(run.run_id)
    assert settled.state.value == "failed"  # so the step that ran it may run it again
    assert (await w.tick()).ran == [run.run_id]


@pytest.mark.asyncio
async def test_a_run_that_is_not_parked_cannot_have_its_operation_resolved(pair):
    """B9: before the deadline recovery is only deferred; nothing can be resolved yet."""
    from packages.runs.operation_resolution import ResolveRefused, resolve_operation

    s1, _, d1, _ = pair
    clock = Clock()
    w = _worker(s1, d1, "w2", clock)
    run = await w.submit("test.flow")
    dead = await w.lease.acquire(run_lease_key(run.run_id), "dead-worker", 1.0, run.run_id,
                                 now=clock.now - 3600)
    await s1.update(run.run_id, {"state": "running", "lease_token": dead})
    op = await OperationLedger(s1).begin(run.run_id, "send_email", {"to": "x"}, {}, dead, 600,
                                         lease_remaining_s=900, now=clock.now)
    await w.tick()  # deferred to the deadline, still recovering
    for happened in (True, False):
        with pytest.raises(ResolveRefused):
            await resolve_operation(s1, run.run_id, op.op_id, happened, "operator")
