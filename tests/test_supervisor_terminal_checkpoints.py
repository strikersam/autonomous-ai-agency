"""A run the supervisor or execute() fails must not be revived at the next restart.

Regression (2026-12-13): these paths marked a run failed in memory only. Its checkpoint
stayed "running"/"queued", so ``restore_in_flight()`` re-queued it at every boot and
the same P1 alert fired again after each deploy.
"""
from __future__ import annotations

import time

import pytest


@pytest.fixture
def orch_and_store(monkeypatch):
    from services.orchestrator_checkpoint import OrchestratorCheckpointStore, _NoopDB
    from services.workflow_orchestrator import get_workflow_orchestrator, reset_orchestrator

    reset_orchestrator()
    orch = get_workflow_orchestrator()
    store = OrchestratorCheckpointStore()
    store._store = _NoopDB()
    monkeypatch.setattr(orch, "_get_checkpoint_store", lambda: store)
    yield orch, store
    reset_orchestrator()


async def _stalled(orch, store, run_id, *, request=True, retries=0):
    from services.workflow_orchestrator import ExecutionRequest, WorkflowRun

    run = WorkflowRun(run_id=run_id)
    if request:
        run._request = ExecutionRequest(request="stalled", user_id="u1")
    run.status = "running"
    run.last_heartbeat = time.time() - 99_999
    run.retry_count = retries
    orch._runs[run_id] = run
    await store.save(run)
    assert [d["run_id"] for d in await store.list_in_flight()] == [run_id]
    return run


async def _supervise(monkeypatch, orch):
    from services.orchestrator_supervisor import OrchestratorSupervisor

    sv = OrchestratorSupervisor()
    monkeypatch.setattr(sv, "_get_orchestrator", lambda: orch)

    async def _quiet(*a, **k):
        return None

    monkeypatch.setattr(sv, "_emit_alert", _quiet)
    await sv._tick()
    await sv._tick()  # the supervisor acts on the second consecutive detection


async def test_retry_budget_failure_is_not_restored(monkeypatch, orch_and_store):
    orch, store = orch_and_store
    monkeypatch.setattr("services.orchestrator_supervisor._MAX_RETRIES", 3)
    run = await _stalled(orch, store, "budget-1", retries=5)
    await _supervise(monkeypatch, orch)
    assert run.status == "failed"
    assert await store.list_in_flight() == []


async def test_stalled_run_without_request_is_not_restored(monkeypatch, orch_and_store):
    orch, store = orch_and_store
    run = await _stalled(orch, store, "noreq-1", request=False)
    await _supervise(monkeypatch, orch)
    assert run.status == "failed"
    assert await store.list_in_flight() == []


async def test_hung_uncancellable_run_is_not_restored(monkeypatch, orch_and_store):
    from services import orchestrator_queue

    orch, store = orch_and_store

    class _HungQueue:
        def is_active(self, run_id):
            return True

        async def cancel_active(self, run_id):
            return False

        async def abandon_active(self, run_id, reason):
            return True

    monkeypatch.setattr(orchestrator_queue, "get_orchestrator_queue", lambda: _HungQueue())
    run = await _stalled(orch, store, "hung-1")
    await _supervise(monkeypatch, orch)
    assert run.status == "failed"
    assert "could not be cancelled" in (run.error or "")
    assert await store.list_in_flight() == []


async def test_kill_switch_refusal_is_not_restored(monkeypatch, orch_and_store):
    from services.workflow_orchestrator import ExecutionRequest

    orch, store = orch_and_store
    run = await _stalled(orch, store, "kill-1")
    monkeypatch.setattr("packages.config.autonomy_limits.kill_switch_engaged", lambda: True)
    result = await orch.execute(ExecutionRequest(request="x", user_id="u1"), resume_run_id="kill-1")
    assert result is run and run.status == "failed"
    assert await store.list_in_flight() == []


async def test_quota_refusal_is_not_restored(monkeypatch, orch_and_store):
    from services.workflow_orchestrator import ExecutionRequest

    orch, store = orch_and_store
    run = await _stalled(orch, store, "quota-1")
    monkeypatch.setattr("packages.config.autonomy_limits.kill_switch_engaged", lambda: False)

    async def _over(user_id):
        return "over the daily cap"

    monkeypatch.setattr("packages.ai.user_token_quota.user_quota_refusal_async", _over)
    result = await orch.execute(ExecutionRequest(request="x", user_id="u1"), resume_run_id="quota-1")
    assert result is run and run.status == "failed"
    assert await store.list_in_flight() == []
