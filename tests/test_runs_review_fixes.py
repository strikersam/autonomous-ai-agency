"""tests/test_runs_review_fixes.py — regressions for the PR #2146 review of the run layer.

Each test pins one defect the review found: an older claim overwriting a newer fence,
a stale composer committing a child result, a bare approval event resuming a durable
run, an approval decision lost between its two writes, an expired request leaving a
run parked forever, worker shutdown releasing a lease under a live executor, and fleet
presence that never named the running root.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from packages.runs import composition_approvals
from packages.runs.approvals import RUN_APPROVALS
from packages.runs import composer as composer_mod
from packages.runs.composer import Composer
from packages.runs.composition import ChildJob, ChildOutcome, CompositionSpec, RetryLater, Step
from packages.runs.lease import RunLease, run_lease_key
from packages.runs.models import RunRecord, RunState
from packages.runs.store import FencedOut, RunStore
from packages.runs.worker import register_workflow
from tests import test_runs_worker as base  # registers test.flow
from tests._runs_backends import open_pair


@pytest.fixture
async def pair(tmp_path: Path):
    async with open_pair("sqlite", tmp_path) as (a, b):
        yield RunStore(a), RunStore(b), a, b


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    base.CALLS.clear()
    base.GATE.clear()
    base.PROVIDER_DOWN["value"] = False


@pytest.mark.asyncio
async def test_an_older_claim_cannot_replace_a_newer_fence(pair):
    s1, _, d1, _ = pair
    w = base._worker(s1, d1, "w1", base.Clock())
    run = await w.submit("test.flow")
    await s1.update(run.run_id, {"lease_token": 7})
    fresh = await s1.get(run.run_id)
    # the lease hands out token 1 (no earlier lease row): it must not lower 7
    assert await w._claim(fresh) is None
    assert (await s1.get(run.run_id)).lease_token == 7


@pytest.mark.asyncio
async def test_a_stale_composer_cannot_commit_a_child_result(pair):
    s1, _, _, _ = pair
    child = await s1.create(RunRecord(state=RunState.RUNNING))
    old, new = Composer(s1, fence_token=1), Composer(s1, fence_token=2)
    await old._stamp_child(child.run_id)
    await new._stamp_child(child.run_id)  # a replacement worker took the child over
    with pytest.raises(FencedOut):
        await old._commit_result(child.run_id, {"state": "succeeded", "output": "stale"})
    with pytest.raises(FencedOut):
        await old._stamp_child(child.run_id)
    await new._commit_result(child.run_id, {"state": "succeeded", "output": "current"})
    assert (await s1.runs.get(child.run_id))["step_result"]["output"] == "current"


@pytest.mark.asyncio
async def test_a_bare_grant_does_not_open_a_durable_gate_on_retry(pair):
    s1, _, d1, _ = pair
    clock = base.Clock()
    w = base._worker(s1, d1, "w1", clock)
    base.PROVIDER_DOWN["value"] = True
    run = await w.submit("test.flow", {"approval": True})
    assert (await w.tick()).outcomes[run.run_id] == "retrying"
    await Composer(s1).approve(run.run_id, "approve")  # no approval record behind it
    base.PROVIDER_DOWN["value"] = False
    clock.now += 3600
    await w.tick()
    assert "publish" not in base.CALLS
    assert (await s1.get(run.run_id)).state is RunState.WAITING_FOR_APPROVAL


@pytest.mark.asyncio
async def test_a_stored_decision_is_delivered_after_a_crash(pair):
    s1, _, d1, _ = pair
    w = base._worker(s1, d1, "w1", base.Clock())
    run = await w.submit("test.flow", {"approval": True})
    await w.tick()
    [pending] = await composition_approvals.pending(s1, run.run_id)
    # the record is approved, then the process stops before the composer is told
    from packages.runs.approvals import RunApprovals
    await RunApprovals(s1).decide(pending.approval_id, True, "operator:test")
    assert (await w.tick()).outcomes[run.run_id] == "succeeded"
    # and a retried decide returns the stored decision instead of failing
    again = await composition_approvals.decide(s1, run.run_id, pending.approval_id, True,
                                               "operator:other")
    assert again.resolver == "operator:test"


@pytest.mark.asyncio
async def test_an_expired_request_is_renewed_while_the_run_waits(pair):
    s1, _, d1, _ = pair
    w = base._worker(s1, d1, "w1", base.Clock())
    run = await w.submit("test.flow", {"approval": True})
    await w.tick()
    [first] = await composition_approvals.pending(s1, run.run_id)
    await s1.table(RUN_APPROVALS).compare_and_set(first.approval_id, {},
                                                  {"expires_at": time.time() - 1})
    await w.tick()
    [second] = await composition_approvals.pending(s1, run.run_id)
    assert second.approval_id != first.approval_id


@pytest.mark.asyncio
async def test_shutdown_stops_the_composer_before_the_lease_is_released(pair):
    s1, _, d1, _ = pair
    w = base._worker(s1, d1, "w1", base.Clock())
    base.GATE["plan"] = asyncio.Event()  # never set: the step hangs until cancelled
    run = await w.submit("test.flow")
    tick = asyncio.create_task(w.tick())
    while "plan" not in base.CALLS:
        await asyncio.sleep(0.01)
    tick.cancel()
    await asyncio.gather(tick, return_exceptions=True)
    leftovers = [t for t in asyncio.all_tasks()
                 if t is not asyncio.current_task() and "Composer.run" in repr(t.get_coro())]
    assert leftovers == [] or all(t.done() for t in leftovers)
    assert (await RunLease(d1).current(run_lease_key(run.run_id)) or {}).get("holder") in ("", None)


@pytest.mark.asyncio
async def test_presence_names_the_run_being_executed(pair):
    s1, _, d1, _ = pair
    w = base._worker(s1, d1, "w1", base.Clock())
    seen: list[str | None] = []
    real = w.fleet.beat

    async def spy(worker_id, state, current, started):
        seen.append(current)
        return await real(worker_id, state, current, started)

    w.fleet.beat = spy  # type: ignore[method-assign]
    run = await w.submit("test.flow")
    await w.tick()
    assert run.run_id in seen


@pytest.mark.asyncio
async def test_the_scan_reaches_old_roots_behind_any_number_of_parked_ones(pair, monkeypatch):
    """Scaled down (2 rows a page, 1 page a tick) to stand for >5,000 parked records."""
    from packages.runs import worker as worker_mod

    s1, _, d1, _ = pair
    monkeypatch.setattr(worker_mod, "_SCAN_LIMIT", 2)
    monkeypatch.setattr(worker_mod, "_SCAN_PAGES", 1)
    w = base._worker(s1, d1, "w1", base.Clock())
    ids = []
    for _ in range(7):
        run = await w.submit("test.flow")
        await s1.update(run.run_id, {"state": "waiting_for_approval",
                                     "waiting_reason": "approval:approve"})
        ids.append(run.run_id)
    seen: set[str] = set()
    for _ in range(4):  # ceil(7 / 2) ticks cover every record, the oldest included
        seen |= {r.run_id for r in await w._candidates()}
    assert ids[0] in seen and set(ids) <= seen


@pytest.mark.asyncio
async def test_a_takeover_fences_every_open_child_before_any_step_runs(pair):
    """Worker B claims the root while A is still inside a child it never re-stamped."""
    s1, _, _, _ = pair
    parent = await s1.create(RunRecord(state=RunState.RUNNING))
    child = await s1.create(RunRecord(parent_run_id=parent.run_id, state=RunState.RUNNING))
    old, new = Composer(s1, fence_token=1), Composer(s1, fence_token=2)
    await old._stamp_child(child.run_id)
    await new._stamp_open_children(parent.run_id)  # B's pass starts: no step has run yet
    with pytest.raises(FencedOut):
        await old._commit_result(child.run_id, {"state": "succeeded", "output": "stale"})
    await old._to_state(child.run_id, RunState.SUCCEEDED, None)  # refused, only logged
    assert (await s1.get(child.run_id)).state is RunState.RUNNING
    await new._stamp_child(child.run_id)  # the owner re-stamping itself is a no-op


_NOTIFY = {"down": True}


def _post_gate_flow(store, data):
    steps = [Step(key="plan", title="plan"), Step(key="approve", title="approve", kind="approval"),
             Step(key="publish", title="publish"), Step(key="notify", title="notify")]

    async def execute(job: ChildJob) -> ChildOutcome:
        base.CALLS.append(job.step.key)
        if job.step.key == "notify" and _NOTIFY["down"]:
            raise RetryLater("provider down", retry_after_s=5)
        return ChildOutcome(success=True, output={"step": job.step.key})

    return CompositionSpec(name="review.post_gate", steps=steps), execute


register_workflow("review.post_gate", _post_gate_flow)


@pytest.mark.asyncio
async def test_a_passed_gate_is_not_reopened_by_steps_after_it(pair, monkeypatch):
    """Publish ran after the approval, so the live digest changed: no second approval."""
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    s1, _, d1, _ = pair
    clock = base.Clock()
    w = base._worker(s1, d1, "w1", clock)
    base.CALLS.clear()
    _NOTIFY["down"] = True
    run = await w.submit("review.post_gate")
    assert (await w.tick()).outcomes[run.run_id] == "waiting_for_approval"
    await base._approve(s1, run.run_id)
    assert (await w.tick()).outcomes[run.run_id] == "retrying"
    _NOTIFY["down"] = False
    clock.now += 3600
    await w.tick()
    final = await s1.get(run.run_id)
    assert final.state is RunState.SUCCEEDED, (final.state, final.waiting_reason)
    assert base.CALLS.count("publish") == 1


@pytest.mark.asyncio
async def test_a_root_recovered_after_its_last_step_still_settles(pair, monkeypatch):
    """The worker died after the publish result was committed, before the root settled."""
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    s1, _, d1, _ = pair
    clock = base.Clock()
    w = base._worker(s1, d1, "w1", clock)
    run = await w.submit("test.flow", {"approval": True})
    await w.tick()
    await base._approve(s1, run.run_id)
    assert (await w.tick()).outcomes[run.run_id] == "succeeded"
    await s1.update(run.run_id, {"state": "running", "completed_at": None})
    clock.now += 3600
    await base._worker(s1, d1, "w2", clock).tick()
    final = await s1.get(run.run_id)
    assert final.state is RunState.SUCCEEDED, (final.state, final.waiting_reason)


@pytest.mark.asyncio
async def test_two_workers_renewing_at_once_open_one_request(pair, monkeypatch):
    """Both scan the parked run, both find no live request: one record, one event."""
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    s1, s2, d1, _ = pair
    w = base._worker(s1, d1, "w1", base.Clock())
    run = await w.submit("test.flow", {"approval": True})
    await w.tick()
    [first] = await s1.table(RUN_APPROVALS).find({"run_id": run.run_id})
    await s1.table(RUN_APPROVALS).compare_and_set(first["approval_id"], {},
                                                  {"expires_at": time.time() - 1})
    real_matching, waiting = composition_approvals._matching, []
    both_looked = asyncio.Event()

    async def look_then_wait(*args):
        found = await real_matching(*args)
        waiting.append(1)
        if len(waiting) == 2:
            both_looked.set()
        await asyncio.wait_for(both_looked.wait(), 5)  # neither inserts before both looked
        return found

    monkeypatch.setattr(composition_approvals, "_matching", look_then_wait)
    a, b = await asyncio.gather(composition_approvals.ensure_requested(s1, run.run_id, "approve"),
                                composition_approvals.ensure_requested(s2, run.run_id, "approve"))
    assert a == b and a != first["approval_id"]
    docs = await s1.table(RUN_APPROVALS).find({"run_id": run.run_id})
    assert len(docs) == 2  # the expired one and exactly one renewal
    asked = [e for e in await s1.list_events(run.run_id, limit=1000)
             if e.kind == "approval_requested" and e.data.get("approval_id") == a]
    assert len(asked) == 1


@pytest.mark.asyncio
async def test_a_worker_that_looked_first_and_inserts_last_reuses_the_same_request(pair,
                                                                                  monkeypatch):
    """B reads before A inserts but inserts after: still one live request (one snapshot)."""
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    s1, s2, d1, _ = pair
    w = base._worker(s1, d1, "w1", base.Clock())
    run = await w.submit("test.flow", {"approval": True})
    await w.tick()
    [first] = await s1.table(RUN_APPROVALS).find({"run_id": run.run_id})
    await s1.table(RUN_APPROVALS).compare_and_set(first["approval_id"], {},
                                                  {"expires_at": time.time() - 1})
    real_matching, calls, a_done = composition_approvals._matching, [], asyncio.Event()

    async def b_stalls(*args):
        found = await real_matching(*args)
        calls.append(1)
        if len(calls) == 1:  # B has looked; it waits until A has inserted
            await asyncio.wait_for(a_done.wait(), 5)
        return found

    monkeypatch.setattr(composition_approvals, "_matching", b_stalls)

    async def a_side():
        await asyncio.sleep(0.05)
        try:
            return await composition_approvals.ensure_requested(s1, run.run_id, "approve")
        finally:
            a_done.set()

    b, a = await asyncio.gather(
        composition_approvals.ensure_requested(s2, run.run_id, "approve"), a_side())
    docs = await s1.table(RUN_APPROVALS).find({"run_id": run.run_id})
    live = [d for d in docs if d["state"] == "pending" and d["expires_at"] > time.time()]
    assert a == b and len(live) == 1
    asked = [e for e in await s1.list_events(run.run_id, limit=1000)
             if e.kind == "approval_requested" and e.data.get("approval_id") == a]
    assert len(asked) == 1


@pytest.mark.asyncio
async def test_a_takeover_between_stamp_check_and_move_refuses_the_stale_move(pair,
                                                                             monkeypatch):
    s1, _, _, _ = pair
    parent = await s1.create(RunRecord(state=RunState.RUNNING))
    child = await s1.create(RunRecord(parent_run_id=parent.run_id, state=RunState.QUEUED))
    old, new = Composer(s1, fence_token=1), Composer(s1, fence_token=2)
    await old._stamp_child(child.run_id)
    real_walk = composer_mod.walk

    async def takeover_lands_first(store, run_id, target, **kw):
        await new._stamp_open_children(parent.run_id)
        return await real_walk(store, run_id, target, **kw)

    monkeypatch.setattr(composer_mod, "walk", takeover_lands_first)
    await old._to_state(child.run_id, RunState.CANCELLED, "stopped before start")  # logged
    assert (await s1.runs.get(child.run_id))["result_fence"] == 2
    assert (await s1.get(child.run_id)).state is RunState.QUEUED


@pytest.mark.asyncio
async def test_a_passed_gate_is_remembered_past_a_thousand_events(pair, monkeypatch):
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    s1, _, d1, _ = pair
    clock = base.Clock()
    w = base._worker(s1, d1, "w1", clock)
    _NOTIFY["down"] = True
    run = await w.submit("review.post_gate")
    await w.tick()
    for i in range(1000):  # a long-lived run: many events before the gate passes
        await s1.append_event(run.run_id, "note", {"i": i})
    await base._approve(s1, run.run_id)
    assert (await w.tick()).outcomes[run.run_id] == "retrying"
    _NOTIFY["down"] = False
    clock.now += 3600
    await w.tick()
    final = await s1.get(run.run_id)
    assert final.state is RunState.SUCCEEDED, (final.state, final.waiting_reason)


@pytest.mark.asyncio
async def test_a_plain_grant_beyond_a_thousand_events_resumes_the_run(pair, monkeypatch):
    """Durable approvals off: the worker and the composer read the same (newest) events."""
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    monkeypatch.setenv("RUNS_DURABLE_APPROVALS", "false")
    s1, _, d1, _ = pair
    clock = base.Clock()
    w = base._worker(s1, d1, "w1", clock)
    run = await w.submit("test.flow", {"approval": True})
    assert (await w.tick()).outcomes[run.run_id] == "waiting_for_approval"
    for i in range(1100):
        await s1.append_event(run.run_id, "note", {"i": i})
    await Composer(s1).approve(run.run_id, "approve")
    clock.now += 1
    await w.tick()
    assert (await s1.get(run.run_id)).state is RunState.SUCCEEDED


@pytest.mark.asyncio
async def test_a_request_whose_opener_stopped_before_announcing_is_announced_on_retry(
        pair, monkeypatch):
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    s1, _, d1, _ = pair
    w = base._worker(s1, d1, "w1", base.Clock())
    run = await w.submit("test.flow", {"approval": True})
    await w.tick()
    [first] = await s1.table(RUN_APPROVALS).find({"run_id": run.run_id})
    await s1.table(RUN_APPROVALS).compare_and_set(first["approval_id"], {},
                                                  {"expires_at": time.time() - 1})
    table_cls = type(s1.table(RUN_APPROVALS))
    real_cas, crashes = table_cls.compare_and_set, [1]

    async def crash_before_claim(self, doc_id, expect, set_, any_of=None):
        if "announced" in set_ and crashes:
            crashes.pop()
            raise RuntimeError("process stopped before announcing")
        return await real_cas(self, doc_id, expect, set_, any_of=any_of)

    monkeypatch.setattr(table_cls, "compare_and_set", crash_before_claim)
    assert await composition_approvals.ensure_requested(s1, run.run_id, "approve") is None
    again = await composition_approvals.ensure_requested(s1, run.run_id, "approve")
    asked = [e for e in await s1.list_events(run.run_id, limit=1000)
             if e.kind == "approval_requested" and e.data.get("approval_id") == again]
    assert again != first["approval_id"] and len(asked) == 1


@pytest.mark.asyncio
async def test_a_takeover_between_stamp_and_start_refuses_the_stale_start(pair, monkeypatch):
    s1, _, _, _ = pair
    parent = await s1.create(RunRecord(state=RunState.RUNNING))
    child = await s1.create(RunRecord(parent_run_id=parent.run_id, state=RunState.QUEUED))
    old, new = Composer(s1, fence_token=1), Composer(s1, fence_token=2)
    real_walk = composer_mod.walk

    async def takeover_lands_first(store, run_id, target, **kw):
        await new._stamp_open_children(parent.run_id)
        return await real_walk(store, run_id, target, **kw)

    monkeypatch.setattr(composer_mod, "walk", takeover_lands_first)
    with pytest.raises(FencedOut):
        await old._run_child(__import__("types").SimpleNamespace(parent=None), None, child)
    assert (await s1.get(child.run_id)).state is RunState.QUEUED


@pytest.mark.asyncio
async def test_a_request_event_that_failed_to_write_is_written_on_a_later_scan(pair, monkeypatch):
    """The claim was taken, then the event write failed: once the claim is stale, retry."""
    from packages.runs import approvals as approvals_mod

    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    s1, _, d1, _ = pair
    w = base._worker(s1, d1, "w1", base.Clock())
    run = await w.submit("test.flow", {"approval": True})
    await w.tick()
    [first] = await s1.table(RUN_APPROVALS).find({"run_id": run.run_id})
    await s1.table(RUN_APPROVALS).compare_and_set(first["approval_id"], {},
                                                  {"expires_at": time.time() - 1})
    real_append, fails = RunStore.append_event, [1]

    async def append_fails_once(self, run_id, kind, data=None, actor=None, event_id=None):
        if kind == "approval_requested" and fails:
            fails.pop()
            raise RuntimeError("store unavailable")
        return await real_append(self, run_id, kind, data, actor, event_id=event_id)

    monkeypatch.setattr(RunStore, "append_event", append_fails_once)
    assert await composition_approvals.ensure_requested(s1, run.run_id, "approve") is None
    monkeypatch.setattr(approvals_mod, "_ANNOUNCE_STALE_S", 0.0)  # the claim is now stale
    aid = await composition_approvals.ensure_requested(s1, run.run_id, "approve")
    assert await composition_approvals.ensure_requested(s1, run.run_id, "approve") == aid
    asked = [e for e in await s1.list_events(run.run_id, limit=1000)
             if e.kind == "approval_requested" and e.data.get("approval_id") == aid]
    assert len(asked) == 1
    assert (await s1.table(RUN_APPROVALS).get(aid))["announced"] is True


@pytest.mark.asyncio
async def test_a_claim_from_an_old_scan_respects_a_newer_retry_time(pair, monkeypatch):
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    s1, _, d1, _ = pair
    clock = base.Clock()
    w = base._worker(s1, d1, "w1", clock)
    run = await w.submit("test.flow")
    await s1.update(run.run_id, {"state": "retrying", "not_before": clock.now - 1})
    seen = await s1.get(run.run_id)  # this worker's scan: due now
    await s1.update(run.run_id, {"not_before": clock.now + 600})  # another worker ran it meanwhile
    assert await w._claim(seen) is None
    lease = await w.lease.current(run_lease_key(run.run_id))
    assert not lease or lease.get("holder") != "w1" or float(lease.get("expires_at", 0)) <= clock.now


@pytest.mark.asyncio
async def test_a_retry_delay_survives_a_stop_before_the_worker_records_it(pair, monkeypatch):
    """The process stops after the root became RETRYING but before the worker's own write."""
    from packages.runs.worker import CompositionWorker

    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    s1, _, d1, _ = pair
    clock = base.Clock()
    w = base._worker(s1, d1, "w1", clock)
    _NOTIFY["down"] = True
    run = await w.submit("review.post_gate")
    await w.tick()
    await base._approve(s1, run.run_id)

    async def stopped(self, *args, **kwargs):
        return (await self.store.get(args[0])).state.value

    monkeypatch.setattr(CompositionWorker, "_after", stopped)
    await w.tick()
    root = await s1.get(run.run_id)
    assert root.state is RunState.RETRYING and root.not_before >= clock.now + 5
    monkeypatch.undo()
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    base.CALLS.clear()
    clock.now += 1  # still inside the step's 5 s delay
    await base._worker(s1, d1, "w2", clock).tick()
    assert "notify" not in base.CALLS


@pytest.mark.asyncio
async def test_a_refused_parallel_step_stops_its_siblings_before_propagating():
    sibling_stopped = asyncio.Event()

    async def refused():
        await asyncio.sleep(0)
        raise FencedOut("a newer composer owns this child")

    async def sibling():
        try:
            await asyncio.Event().wait()
        finally:
            sibling_stopped.set()

    with pytest.raises(FencedOut):
        await composer_mod._gather_all_or_none([refused(), sibling()])
    assert sibling_stopped.is_set()  # stopped and awaited, not left running


@pytest.mark.asyncio
async def test_a_takeover_of_a_running_child_refuses_the_stale_start(pair, monkeypatch):
    """The child is already RUNNING (the newer composer started it): the old one stops."""
    s1, _, _, _ = pair
    parent = await s1.create(RunRecord(state=RunState.RUNNING))
    child = await s1.create(RunRecord(parent_run_id=parent.run_id, state=RunState.QUEUED))
    await composer_mod.walk(s1, child.run_id, RunState.RUNNING, token=None)
    old, new = Composer(s1, fence_token=1), Composer(s1, fence_token=2)
    real_walk = composer_mod.walk

    async def takeover_lands_first(store, run_id, target, **kw):
        await new._stamp_open_children(parent.run_id)
        return await real_walk(store, run_id, target, **kw)

    monkeypatch.setattr(composer_mod, "walk", takeover_lands_first)
    with pytest.raises(FencedOut):
        await old._run_child(__import__("types").SimpleNamespace(parent=None), None, child)
    assert (await s1.runs.get(child.run_id))["result_fence"] == 2


@pytest.mark.asyncio
async def test_an_early_plain_grant_is_kept_behind_a_thousand_later_events(pair, monkeypatch):
    """Durable approvals off: granted, the next step defers, then 1100 events: no re-ask."""
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    monkeypatch.setenv("RUNS_DURABLE_APPROVALS", "false")
    s1, _, d1, _ = pair
    clock = base.Clock()
    w = base._worker(s1, d1, "w1", clock)
    _NOTIFY["down"] = True
    run = await w.submit("review.post_gate")
    await w.tick()
    await Composer(s1).approve(run.run_id, "approve")
    assert (await w.tick()).outcomes[run.run_id] == "retrying"  # notify deferred
    for i in range(1100):
        await s1.append_event(run.run_id, "note", {"i": i})
    _NOTIFY["down"] = False
    clock.now += 3600
    await w.tick()
    final = await s1.get(run.run_id)
    assert final.state is RunState.SUCCEEDED, (final.state, final.waiting_reason)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop,expected", [("cancel", "cancelled"), ("deadline", "timed_out")])
async def test_a_retry_time_never_holds_back_a_cancel_or_deadline(pair, monkeypatch, stop, expected):
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    s1, _, d1, _ = pair
    clock = base.Clock()
    w = base._worker(s1, d1, "w1", clock)
    run = await w.submit("test.flow")
    fields = {"state": "retrying", "not_before": clock.now + 600}
    fields.update({"cancel_requested": True} if stop == "cancel" else {"deadline_at": clock.now - 1})
    await s1.update(run.run_id, fields)
    assert (await w.tick()).outcomes.get(run.run_id) == expected


@pytest.mark.asyncio
async def test_recovery_honours_a_retry_time_written_before_the_worker_stopped(pair, monkeypatch):
    """The worker wrote not_before, then stopped before the root became RETRYING."""
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    s1, _, d1, _ = pair
    clock = base.Clock()
    w = base._worker(s1, d1, "w1", clock)
    _NOTIFY["down"] = True
    run = await w.submit("review.post_gate")
    await w.tick()
    await base._approve(s1, run.run_id)
    _NOTIFY["down"] = False
    await s1.update(run.run_id, {"state": "running", "not_before": clock.now + 300})
    base.CALLS.clear()
    report = await base._worker(s1, d1, "w2", clock).tick()
    assert run.run_id in report.recovered
    assert "notify" not in base.CALLS
    assert (await s1.get(run.run_id)).state is RunState.QUEUED
    clock.now += 301
    await base._worker(s1, d1, "w2", clock).tick()
    assert (await s1.get(run.run_id)).state is RunState.SUCCEEDED


async def _requested_events(store, run_id, approval_id):
    return [e for e in await store.list_events(run_id, limit=1000)
            if e.kind == "approval_requested" and e.data.get("approval_id") == approval_id]


@pytest.mark.asyncio
async def test_a_request_decided_before_its_event_was_written_still_gets_it(pair, monkeypatch):
    from packages.runs import approvals as approvals_mod

    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    s1, _, d1, _ = pair
    clock = base.Clock()
    w = base._worker(s1, d1, "w1", clock)
    real_append, fails = RunStore.append_event, [1]

    async def append_fails_once(self, run_id, kind, data=None, actor=None, event_id=None):
        if kind == "approval_requested" and (data or {}).get("approval_id") and fails:
            fails.pop()
            raise RuntimeError("store unavailable")
        return await real_append(self, run_id, kind, data, actor, event_id=event_id)

    monkeypatch.setattr(RunStore, "append_event", append_fails_once)
    run = await w.submit("test.flow", {"approval": True})
    await w.tick()
    [doc] = await s1.table(RUN_APPROVALS).find({"run_id": run.run_id})
    assert doc["announced"] == "pending"  # the write failed after the claim
    await base._approve(s1, run.run_id)  # decided before any retry
    monkeypatch.setattr(approvals_mod, "_ANNOUNCE_STALE_S", 0.0)
    clock.now += 1
    await w.tick()
    assert len(await _requested_events(s1, run.run_id, doc["approval_id"])) == 1
    assert (await s1.get(run.run_id)).state is RunState.SUCCEEDED


@pytest.mark.asyncio
async def test_a_stalled_announcer_and_its_successor_write_one_event(pair, monkeypatch):
    from packages.runs import approvals as approvals_mod

    s1, _, _, _ = pair
    run = await s1.create(RunRecord(state=RunState.WAITING_FOR_APPROVAL))
    table = s1.table(RUN_APPROVALS)
    await table.insert_if_absent("apr_x", {"approval_id": "apr_x", "run_id": run.run_id,
                                           "action_hash": "h", "reason": "r", "state": "pending"})
    approvals = approvals_mod.RunApprovals(s1)
    real_append, entered, go_on = RunStore.append_event, asyncio.Event(), asyncio.Event()

    async def first_stalls(self, run_id, kind, data=None, actor=None, event_id=None):
        if not entered.is_set():
            entered.set()
            await go_on.wait()  # stalls past the stale limit
        return await real_append(self, run_id, kind, data, actor, event_id=event_id)

    monkeypatch.setattr(RunStore, "append_event", first_stalls)
    first = asyncio.create_task(approvals.deliver_announcement(await table.get("apr_x")))
    await asyncio.wait_for(entered.wait(), 10)
    monkeypatch.setattr(approvals_mod, "_ANNOUNCE_STALE_S", 0.0)
    await approvals.deliver_announcement(await table.get("apr_x"))  # takes the stale claim over
    go_on.set()
    await first
    assert len(await _requested_events(s1, run.run_id, "apr_x")) == 1
    assert (await table.get("apr_x"))["announced"] is True
