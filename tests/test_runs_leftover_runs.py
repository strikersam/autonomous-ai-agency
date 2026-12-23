"""Runs left behind by closed or deleted tasks (production, 2026-12-23: 107 "in flight", 2 working)."""
from __future__ import annotations

import time

import pytest

from packages.runs import task_binding
from packages.runs.models import RunRecord, RunState
from packages.runs.recovery import RecoveryService
from tasks.models import Task, TaskStatus
from tests._runs_task_fixtures import reset_process_state, sqlite_pair

LATER = 600 + 5  # past the default RUNS_LEASE_TTL_SEC


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    reset_process_state(monkeypatch)
    monkeypatch.setenv("RUNS_LEDGER_ENABLED", "true")
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    monkeypatch.delenv("AGENCY_KILL_SWITCH", raising=False)


async def _task(store, status: TaskStatus) -> Task:
    task = Task(owner_id="o@x.com", title="t", status=status, pending_agent_run=False)
    await store.create(task)
    return task


@pytest.mark.anyio
@pytest.mark.parametrize("status", [TaskStatus.WONT_DO, TaskStatus.DONE, TaskStatus.FAILED])
async def test_a_due_run_does_not_reopen_a_closed_task(tmp_path, status):
    async with sqlite_pair(tmp_path) as (store, _):
        task = await _task(store, status)
        runs = task_binding.run_store_for(store)
        await runs.create(RunRecord(task_id=task.task_id, state=RunState.QUEUED,
                                    not_before=time.time() - 1))

        report = await RecoveryService(store).tick()

        assert report.requeued == []
        stored = await store.get(task.task_id)
        assert stored.status is status and stored.pending_agent_run is False


@pytest.mark.anyio
@pytest.mark.parametrize("status, expected", [
    (TaskStatus.WONT_DO, RunState.CANCELLED), (TaskStatus.DONE, RunState.SUCCEEDED),
    (TaskStatus.FAILED, RunState.FAILED), (None, RunState.CANCELLED)])
@pytest.mark.parametrize("state", [RunState.QUEUED, RunState.RETRYING])
async def test_a_leftover_run_is_settled_like_its_task(tmp_path, status, expected, state):
    async with sqlite_pair(tmp_path) as (store, _):
        task_id = (await _task(store, status)).task_id if status else "task_deleted"
        runs = task_binding.run_store_for(store)
        run = await runs.create(RunRecord(task_id=task_id, state=state))

        report = await RecoveryService(store).tick(now=time.time() + LATER)

        assert report.settled == [run.run_id]
        assert (await runs.get(run.run_id)).state is expected
        if status:
            assert (await store.get(task_id)).status is status


@pytest.mark.anyio
async def test_waiting_runs_that_are_still_wanted_are_left_alone(tmp_path):
    async with sqlite_pair(tmp_path) as (store, _):
        runs = task_binding.run_store_for(store)
        open_run = await runs.create(RunRecord(
            task_id=(await _task(store, TaskStatus.TODO)).task_id, state=RunState.RETRYING))
        root = await runs.create(RunRecord(state=RunState.WAITING_FOR_AGENT,
                                           dispatch={"kind": "composition"}))
        child = await runs.create(RunRecord(task_id="derived-id", root_run_id=root.run_id,
                                            parent_run_id=root.run_id, state=RunState.RETRYING))
        closed = await runs.create(RunRecord(
            task_id=(await _task(store, TaskStatus.WONT_DO)).task_id, state=RunState.RETRYING))
        service = RecoveryService(store)

        assert (await service.tick()).settled == []  # just changed: its writer may still be busy
        assert (await service.tick(now=time.time() + LATER)).settled == [closed.run_id]
        for run in (open_run, child):
            assert (await runs.get(run.run_id)).state is RunState.RETRYING
