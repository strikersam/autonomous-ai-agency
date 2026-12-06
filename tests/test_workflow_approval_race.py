"""Two approvals of one run in flight: a failed save must not undo the other's approval (#2080).

Tap A's save fails while tap B's approval is set or already saved. Before the fix, A's rollback
cleared the approval fields B had set, so B's queued job parked the run again while the chat
said "Approved".
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from services import orchestrator_queue as oq
from services import orchestrator_supervisor as sup_mod
from services import workflow_orchestrator as wo
from services.workflow_run_guards import ApprovalNotPersisted


@pytest.fixture(autouse=True)
def _durable(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_QUEUE_DURABLE", "true")

    class _Refusing:  # nothing is executed; only the approval fields matter here
        async def enqueue(self, *a, **k): return False

    monkeypatch.setattr(oq, "_queue", _Refusing())
    monkeypatch.setattr(sup_mod, "workflow_execute_job", lambda req: ("k", {}))


class _Store:
    """save_strict fails on the calls listed in *fail*; the first call waits for *release*."""

    def __init__(self, fail: set[int]) -> None:
        self.calls = 0
        self.fail = fail
        self.release = asyncio.Event()
        self.saved: list[tuple] = []

    async def save_strict(self, run) -> None:
        self.calls += 1
        n = self.calls
        doc = (run.approved, run.approved_by)  # built before the write suspends, as the real store does
        if n == 1:
            await self.release.wait()
        if n in self.fail:
            raise RuntimeError("mongo down")
        self.saved.append(doc)


def _orch(store: _Store):
    orch = object.__new__(wo.WorkflowOrchestrator)
    orch._checkpoint_store = store
    run = SimpleNamespace(run_id="R1", status="awaiting_approval", approved=False,
                          approved_by=None, approved_at=None, _request=SimpleNamespace())
    orch._runs = {"R1": run}
    return orch, run


async def test_a_failed_save_does_not_clear_a_concurrent_approval():
    store = _Store(fail={1})
    orch, run = _orch(store)
    a = asyncio.create_task(orch.approve_async("R1", approved_by="A"))
    await asyncio.sleep(0.05)  # A is inside its save
    b = asyncio.create_task(orch.approve_async("R1", approved_by="B"))
    await asyncio.sleep(0.05)
    store.release.set()
    with pytest.raises(ApprovalNotPersisted):
        await a
    await b
    assert store.saved == [(True, "B")]
    assert (run.approved, run.approved_by) == (True, "B")  # the saved approval survives


async def test_a_failed_later_save_keeps_the_earlier_saved_approval():
    store = _Store(fail={2})
    orch, run = _orch(store)
    a = asyncio.create_task(orch.approve_async("R1", approved_by="A"))
    await asyncio.sleep(0.05)
    b = asyncio.create_task(orch.approve_async("R1", approved_by="B"))
    await asyncio.sleep(0.05)
    store.release.set()
    await a
    with pytest.raises(ApprovalNotPersisted):
        await b
    assert store.saved == [(True, "A")]
    assert (run.approved, run.approved_by) == (True, "A")  # B's failure restores A's, not False


async def test_a_lone_failed_save_still_leaves_the_run_unapproved():
    store = _Store(fail={1})
    store.release.set()
    orch, run = _orch(store)
    with pytest.raises(ApprovalNotPersisted):
        await orch.approve_async("R1", approved_by="A")
    assert (run.approved, run.approved_by, run.approved_at) == (False, None, None)


async def test_the_saved_approval_is_the_one_written_not_one_set_during_the_save():
    store = _Store(fail={2})
    orch, run = _orch(store)
    a = asyncio.create_task(orch.approve_async("R1", approved_by="A"))
    await asyncio.sleep(0.05)  # A is inside its save
    orch.approve("R1", approved_by="telegram:9")  # an unlocked caller, as telegram_bot does
    store.release.set()
    await a
    with pytest.raises(ApprovalNotPersisted):
        await orch.approve_async("R1", approved_by="B")
    assert store.saved == [(True, "A")]
    assert (run.approved, run.approved_by) == (True, "A")  # rollback agrees with what was saved
