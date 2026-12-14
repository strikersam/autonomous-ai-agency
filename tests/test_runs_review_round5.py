"""Fifth review round on durable runs (PR #2146): one regression test per finding."""
from __future__ import annotations

from pathlib import Path

import pytest

from packages.runs.composition import ChildOutcome, CompositionSpec, Step
from packages.runs.store import RunStore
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


def _tenant_flow(company: str):
    def factory(store, data):
        async def execute(job):
            return ChildOutcome(success=True, output={})
        return CompositionSpec(name=f"round5.{company}", steps=[Step(key="a", title="a")],
                               company_id=company), execute
    return factory


register_workflow("round5.tenant_a", _tenant_flow("tenant-a"))
register_workflow("round5.tenant_b", _tenant_flow("tenant-b"))


@pytest.mark.asyncio
async def test_an_idempotency_key_is_scoped_to_the_factorys_company(pair):
    """Two companies' workflows with one key get two runs, each in its own company."""
    s1, _, d1, _ = pair
    w = base._worker(s1, d1, "w1", base.Clock())
    a = await w.submit("round5.tenant_a", idempotency_key="k")
    b = await w.submit("round5.tenant_b", idempotency_key="k")
    assert a.run_id != b.run_id
    assert (a.company_id, b.company_id) == ("tenant-a", "tenant-b")
    again = await w.submit("round5.tenant_a", idempotency_key="k")
    assert again.run_id == a.run_id


async def _crash_inside_work(s1, d1, clock):
    """w1 dies while the 'work' child runs: root and child are left RUNNING, lease expired."""
    import asyncio

    from packages.runs.lease import RunLease, run_lease_key
    from packages.runs.models import RunState

    w1 = base._worker(s1, d1, "w1", clock)
    run = await w1.submit("test.flow")
    base.GATE["work"] = asyncio.Event()
    crashed = asyncio.create_task(w1.tick())
    for _ in range(200):
        if "work" in base.CALLS:
            break
        await asyncio.sleep(0.01)
    crashed.cancel()
    await asyncio.gather(crashed, return_exceptions=True)
    base.GATE.pop("work")
    children = {c.phase: c for c in await s1.list(parent_run_id=run.run_id, limit=10)}
    await s1.update(run.run_id, {"state": "running"})
    await s1.update(children["step:work"].run_id, {"state": "running"})
    await RunLease(d1)._table.compare_and_set(
        run_lease_key(run.run_id), {}, {"holder": "w1", "expires_at": clock.now + 30})
    clock.now += 31
    assert (await s1.get(children["step:plan"].run_id)).state is RunState.SUCCEEDED
    return run, children["step:plan"], children["step:work"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["cancel", "deadline", "dead_letter"])
async def test_a_terminal_root_leaves_no_child_running(pair, monkeypatch, stop):
    """No executor is left for a dead worker's running child: the terminal path settles it."""
    from packages.runs.models import RunState

    s1, _, d1, _ = pair
    clock = base.Clock()
    run, plan, work = await _crash_inside_work(s1, d1, clock)
    if stop == "cancel":
        await s1.update(run.run_id, {"cancel_requested": True})
    elif stop == "deadline":
        await s1.update(run.run_id, {"deadline_at": clock.now - 1})
    else:
        monkeypatch.setenv("RUNS_MAX_ATTEMPTS", "1")
    await base._worker(s1, d1, "w2", clock).tick()
    assert (await s1.get(run.run_id)).is_terminal
    assert (await s1.get(work.run_id)).state is RunState.CANCELLED
    assert (await s1.get(plan.run_id)).state is RunState.SUCCEEDED  # finished work is kept
    assert base.CALLS.count("work") == 1  # nothing was re-run on the way to terminal


@pytest.mark.asyncio
async def test_a_grant_does_not_carry_over_to_a_changed_workflow(pair, monkeypatch):
    """Parked and granted under version 1; a deploy registers version 2: ask again."""
    from packages.runs.models import RunState
    from packages.runs.worker import _REGISTRY

    s1, _, d1, _ = pair
    clock = base.Clock()
    w = base._worker(s1, d1, "w1", clock)
    run = await w.submit("test.flow", {"approval": True})
    await w.tick()
    parked = await s1.get(run.run_id)
    assert parked.state is RunState.WAITING_FOR_APPROVAL
    await base._approve(s1, run.run_id)
    version, factory = _REGISTRY["test.flow"]
    try:
        register_workflow("test.flow", factory, version="2")  # the deploy
        base.CALLS.clear()
        await w.tick()
        assert "publish" not in base.CALLS
        assert (await s1.get(run.run_id)).state is RunState.WAITING_FOR_APPROVAL
        await base._approve(s1, run.run_id)  # a new request, approved for version 2
        await w.tick()
        assert "publish" in base.CALLS
    finally:
        register_workflow("test.flow", factory, version=version)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["memory", "mongo", "sqlite"])
async def test_a_composer_that_lost_the_root_cannot_touch_its_reservations(tmp_path, kind):
    """B holds the root (token 2) with $0.60 reserved; stale A (token 1) can't reset or move it."""
    from packages.runs import budget as run_budget
    from packages.runs.composer import Composer, _Ctx
    from packages.runs.models import RunRecord
    from packages.runs.store import FencedOut

    async with open_pair(kind, tmp_path) as (a, _):
        store = RunStore(a)
        root = await store.create(RunRecord(budget={"max_cost_usd": 1.0}))
        await store.update(root.run_id, {"lease_token": 2})
        assert await run_budget.try_reserve(store, root.run_id, 600_000, token=2) == 600_000

        stale = Composer(store, fence_token=1)
        ctx = _Ctx(parent=await store.get(root.run_id), sem=None)
        with pytest.raises(FencedOut):
            await stale._init_reservation(ctx)  # would have reset B's hold to zero
        with pytest.raises(FencedOut):
            await run_budget.try_reserve(store, root.run_id, 600_000, token=1)
        with pytest.raises(FencedOut):
            await run_budget.release_reservation(store, root.run_id, 600_000, token=1)
        assert (await store.get(root.run_id)).reserved_micro_usd == 600_000
        # B's second $0.60 step still does not fit: the counter kept B's first hold.
        assert await run_budget.try_reserve(store, root.run_id, 600_000, token=2) is None
        # Tokenless callers keep working as before.
        assert await run_budget.try_reserve(store, root.run_id, 100_000) == 100_000


def _failing_request_append(monkeypatch, failures: int):
    """Fail the next *failures* writes of a request's approval_requested event."""
    real_append, left = RunStore.append_event, [failures]

    async def append(self, run_id, kind, data=None, actor=None, event_id=None):
        if kind == "approval_requested" and (data or {}).get("approval_id") and left[0] > 0:
            left[0] -= 1
            raise RuntimeError("store unavailable")
        return await real_append(self, run_id, kind, data, actor, event_id=event_id)

    monkeypatch.setattr(RunStore, "append_event", append)


async def _requested(store, run_id):
    return [e for e in await store.list_events(run_id, limit=1000)
            if e.kind == "approval_requested" and e.data.get("approval_id")]


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [1, 2])
async def test_a_decided_request_gets_its_event_before_the_run_moves_on(pair, monkeypatch, failures):
    """The claim is fresh (no 30 s wait), and a failed delivery keeps the run parked."""
    from packages.runs.models import RunState

    s1, _, d1, _ = pair
    clock = base.Clock()
    w = base._worker(s1, d1, "w1", clock)
    _failing_request_append(monkeypatch, failures)
    run = await w.submit("test.flow", {"approval": True})
    await w.tick()  # the request's first write fails
    await base._approve(s1, run.run_id)
    clock.now += 1  # well inside _ANNOUNCE_STALE_S
    await w.tick()  # with two failures, this delivery fails too: the run must stay parked
    if failures == 2:
        assert (await s1.get(run.run_id)).state is RunState.WAITING_FOR_APPROVAL
        assert await _requested(s1, run.run_id) == []
        clock.now += 1
        await w.tick()
    assert len(await _requested(s1, run.run_id)) == 1
    assert (await s1.get(run.run_id)).state is RunState.SUCCEEDED


@pytest.mark.asyncio
async def test_a_composer_whose_token_is_stale_does_not_start_on_a_running_root(pair):
    """The root is already RUNNING under a newer token: walk() returns, the fence refuses."""
    from packages.runs.composer import Composer
    from packages.runs.models import RunRecord, RunState
    from packages.runs.store import FencedOut

    s1, _, _, _ = pair
    root = await s1.create(RunRecord(state=RunState.RUNNING,
                                     dispatch={"kind": "composition", "workflow": "test.flow"}))
    await s1.update(root.run_id, {"lease_token": 2})
    spec, execute = _REG_TEST_FLOW()
    with pytest.raises(FencedOut):
        await Composer(s1, execute, fence_token=1).run(root.run_id, spec)
    assert await s1.list(parent_run_id=root.run_id, limit=10) == []


def _REG_TEST_FLOW():
    from packages.runs.worker import _REGISTRY
    return _REGISTRY["test.flow"][1](None, {})
