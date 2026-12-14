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
from packages.runs.composer import Composer
from packages.runs.lease import RunLease, run_lease_key
from packages.runs.models import RunRecord, RunState
from packages.runs.store import FencedOut, RunStore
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
