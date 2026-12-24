"""Issue 2036: open CodeRabbit findings on the workflow side of the durable queue (PR 2017).

Comments 4665143189, 4665143196, 4665143202, 4665143209 and 4665143215.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from services import orchestrator_queue as oq
from services import orchestrator_supervisor as sup
from services.orchestrator_checkpoint import OrchestratorCheckpointStore
from services.workflow_orchestrator import (
    ExecutionRequest,
    Phase,
    WorkflowOrchestrator,
    WorkflowRun,
)

_DONE = "done"  # a phase output placeholder: skip detection only needs it to be set


# ── fakes ───────────────────────────────────────────────────────────────────────

class _Cursor:
    def __init__(self, docs: list[dict]) -> None:
        self.docs = docs

    async def to_list(self, length: int | None = None) -> list[dict]:
        return self.docs[:length] if length else list(self.docs)


class _Collection:
    """The slice of a motor collection the checkpoint store uses."""

    def __init__(self) -> None:
        self.docs: dict[str, dict] = {}
        self.fail_writes = False
        self.writes = 0

    async def replace_one(self, flt: dict, doc: dict, upsert: bool = False) -> None:
        if self.fail_writes:
            raise RuntimeError("write refused")
        self.writes += 1
        self.docs[flt["run_id"]] = dict(doc)

    async def find_one(self, flt: dict) -> dict | None:
        doc = self.docs.get(flt["run_id"])
        return dict(doc) if doc else None

    def find(self, flt: dict) -> _Cursor:
        excluded = flt["status"]["$nin"]
        return _Cursor([dict(d) for d in self.docs.values() if d["status"] not in excluded])


class _DB:
    def __init__(self) -> None:
        self.orchestrator_checkpoints = _Collection()


def _store() -> tuple[OrchestratorCheckpointStore, _Collection]:
    store = OrchestratorCheckpointStore()
    db = _DB()
    store._store = db
    return store, db.orchestrator_checkpoints


def _seed(col: _Collection, run_id: str, status: str, **snapshot: Any) -> None:
    snap = {"run_id": run_id, "status": status, **snapshot}
    col.docs[run_id] = {"run_id": run_id, "status": status, "snapshot": snap}


def _orchestrator(monkeypatch, store) -> tuple[WorkflowOrchestrator, list[Phase]]:
    """An orchestrator whose phase handlers only record that they ran."""
    monkeypatch.setattr("packages.config.autonomy_limits.kill_switch_engaged", lambda: False)
    orch = WorkflowOrchestrator()
    orch._checkpoint_store = store
    ran: list[Phase] = []

    def _recorder(phase: Phase):
        async def _handler(run, req) -> None:
            ran.append(phase)
        return _handler

    orch._phase_handlers = {phase: _recorder(phase) for phase in Phase}
    return orch, ran


class _Queue:
    """Records enqueues; ``cancellable=False`` models a task that ignores cancellation."""

    def __init__(self, *, active: bool = False, cancellable: bool = True) -> None:
        self.active, self.cancellable = active, cancellable
        self.enqueued: list[tuple] = []
        self.on_enqueue = None

    def is_active(self, run_id: str) -> bool:
        return self.active

    async def cancel_active(self, run_id: str) -> bool:
        return self.cancellable

    async def abandon_active(self, run_id: str, reason: str) -> bool:
        return True

    async def enqueue(self, run_id, fn, *args, durable_job=None, **kwargs) -> bool:
        if self.on_enqueue is not None:
            self.on_enqueue()
        self.enqueued.append((run_id, fn, args, kwargs))
        return True


@pytest.fixture
def queue(monkeypatch) -> _Queue:
    q = _Queue()
    monkeypatch.setattr(oq, "get_orchestrator_queue", lambda: q)

    async def _no_alert(self, message, *, run_id, severity="p1") -> None:
        return None

    monkeypatch.setattr(sup.OrchestratorSupervisor, "_emit_alert", _no_alert)
    return q


# ── 4665143189: an abandoned attempt cannot overwrite the workflow outcome ──────

async def test_an_abandoned_attempt_does_not_publish_its_late_outcome(monkeypatch, queue):
    store, col = _store()
    orch, ran = _orchestrator(monkeypatch, store)
    entered, release = asyncio.Event(), asyncio.Event()

    async def _stuck_classify(run, req) -> None:
        ran.append(Phase.CLASSIFY)
        entered.set()
        await release.wait()

    orch._phase_handlers[Phase.CLASSIFY] = _stuck_classify
    req = ExecutionRequest(request="do it", auto_approve=True)
    task = asyncio.create_task(orch.execute(req, resume_run_id="wf-abandoned"))
    await asyncio.wait_for(entered.wait(), 60)  # the first run also imports, for seconds on a busy machine

    queue.active, queue.cancellable = True, False  # the supervisor finds it hung and not cancellable
    run = orch.get_run("wf-abandoned")
    await sup.OrchestratorSupervisor()._requeue_stalled(run, orch, 0)
    assert run.status == "failed"
    writes_at_abandon = col.writes

    release.set()  # the stuck handler finally returns
    await asyncio.wait_for(task, 60)
    assert orch.get_run("wf-abandoned").status == "failed"
    assert ran == [Phase.CLASSIFY]  # it did not go on to later phases
    assert col.writes == writes_at_abandon  # nor checkpoint over the failure
    assert queue.enqueued == []


async def test_a_new_attempt_still_publishes_its_outcome(monkeypatch, queue):
    store, _ = _store()
    orch, _ = _orchestrator(monkeypatch, store)
    req = ExecutionRequest(request="do it", auto_approve=True)
    first = await orch.execute(req, resume_run_id="wf-again")
    first.status = "failed"
    second = await orch.execute(req, resume_run_id="wf-again")
    assert second.status == "done"


# ── 4665143196: a run waiting for approval is not stall-requeued ────────────────

def _parked_run(run_id: str, *, approved: bool) -> WorkflowRun:
    run = WorkflowRun(run_id=run_id, status="awaiting_approval", approved=approved)
    run.plan = _DONE
    run.last_heartbeat = time.time() - 10_000
    run._request = ExecutionRequest(request="do it")
    return run


@pytest.mark.parametrize("approved,requeued", [(False, False), (True, True)])
async def test_stall_recovery_skips_unapproved_parked_runs(monkeypatch, queue, approved, requeued):
    orch = WorkflowOrchestrator()
    run = _parked_run("wf-parked", approved=approved)
    orch._runs[run.run_id] = run
    monkeypatch.setattr(sup.OrchestratorSupervisor, "_get_orchestrator", staticmethod(lambda: orch))
    supervisor = sup.OrchestratorSupervisor()
    await supervisor._tick()
    await supervisor._tick()
    assert bool(queue.enqueued) is requeued
    if not requeued:
        assert run.status == "awaiting_approval" and run.retry_count == 0


async def test_a_resume_past_an_unapproved_plan_parks_at_the_gate(monkeypatch):
    store, col = _store()
    orch, ran = _orchestrator(monkeypatch, store)
    run = _parked_run("wf-resume", approved=False)
    run.classify = _DONE
    orch._runs[run.run_id] = run
    out = await orch.execute(ExecutionRequest(request="do it"), resume_run_id="wf-resume")
    assert out.status == "awaiting_approval"
    assert Phase.EXECUTE not in ran and ran == []
    assert col.docs["wf-resume"]["snapshot"]["status"] == "awaiting_approval"


async def test_an_auto_approved_resume_past_plan_continues(monkeypatch):
    store, _ = _store()
    orch, ran = _orchestrator(monkeypatch, store)
    run = _parked_run("wf-auto", approved=False)
    run.status = "running"
    orch._runs[run.run_id] = run
    req = ExecutionRequest(request="do it", auto_approve=True)
    out = await orch.execute(req, resume_run_id="wf-auto")
    assert out.status == "done" and Phase.EXECUTE in ran


# ── 4665143202: the approval is persisted before the durable job is queued ─────

def _awaiting(orch: WorkflowOrchestrator, run_id: str) -> WorkflowRun:
    run = WorkflowRun(run_id=run_id, status="awaiting_approval")
    run.plan = _DONE
    run._request = ExecutionRequest(request="do it")
    orch._runs[run_id] = run
    return run


@pytest.fixture
def durable_on(monkeypatch) -> None:
    monkeypatch.setattr("packages.config.runs_settings.orchestrator_queue_durable", lambda: True)


async def test_approve_async_persists_the_approval_before_enqueueing(monkeypatch, queue, durable_on):
    store, col = _store()
    orch, _ = _orchestrator(monkeypatch, store)
    _awaiting(orch, "wf-approve")
    seen: list = []
    queue.on_enqueue = lambda: seen.append((col.docs.get("wf-approve") or {}).get("snapshot", {}).get("approved"))
    run = await orch.approve_async("wf-approve", approved_by="op")
    assert seen == [True]
    assert run.status == "queued"


async def test_approve_async_is_not_queued_when_the_approval_cannot_be_saved(monkeypatch, queue, durable_on):
    store, col = _store()
    orch, _ = _orchestrator(monkeypatch, store)
    run = _awaiting(orch, "wf-nosave")
    col.fail_writes = True
    with pytest.raises(Exception):
        await orch.approve_async("wf-nosave", approved_by="op")
    assert queue.enqueued == []
    assert run.status == "awaiting_approval"
    assert run.approved is False and run.approved_by is None


# ── 4665143209: a startup takeover re-reads the checkpoint after the claim ──────

async def _restored_job(monkeypatch, queue) -> tuple[WorkflowOrchestrator, list[Phase], _Collection, tuple]:
    store, col = _store()
    orch, ran = _orchestrator(monkeypatch, store)
    outputs = {p: _DONE for p in ("classify", "plan", "specialist", "preflight", "bound_context")}
    _seed(col, "wf-restored", "running", approved=True,
          _request={"request": "do it"}, **outputs)
    assert await orch.restore_in_flight() == 1
    (run_id, fn, args, kwargs), = queue.enqueued
    return orch, ran, col, (fn, args, kwargs)


async def test_a_restored_run_resumes_from_the_checkpoint_written_after_the_snapshot(monkeypatch, queue):
    orch, ran, col, (fn, args, kwargs) = await _restored_job(monkeypatch, queue)
    # the previous owner checkpointed EXECUTE after this process read its startup snapshot
    col.docs["wf-restored"]["snapshot"]["execution"] = _DONE
    await fn(*args, **kwargs)
    assert Phase.EXECUTE not in ran
    assert orch.get_run("wf-restored").status == "done"


async def test_a_restored_run_whose_checkpoint_is_gone_fails_closed(monkeypatch, queue):
    orch, ran, col, (fn, args, kwargs) = await _restored_job(monkeypatch, queue)
    col.docs.clear()
    with pytest.raises(sup.CheckpointUnavailable):
        await fn(*args, **kwargs)
    assert ran == []


# ── 4665143215: a takeover loads its checkpoint by run id ───────────────────────

async def test_a_takeover_finds_a_checkpoint_outside_the_startup_scan_window(monkeypatch):
    store, col = _store()
    orch, _ = _orchestrator(monkeypatch, store)
    for i in range(250):  # the startup scan returns at most 200
        _seed(col, f"wf-{i:03d}", "running", retry_count=i)
    run = await orch.load_checkpointed_run("wf-249", refresh=True)
    assert run is not None and run.retry_count == 249


async def test_a_takeover_of_a_settled_checkpoint_still_fails_closed(monkeypatch):
    store, col = _store()
    orch, _ = _orchestrator(monkeypatch, store)
    _seed(col, "wf-settled", "failed")
    assert await orch.load_checkpointed_run("wf-settled", refresh=True) is None
