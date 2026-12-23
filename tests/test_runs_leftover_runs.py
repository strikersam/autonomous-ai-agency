"""Runs left behind by closed or deleted tasks (production, 2026-12-23: 107 "in flight", 2 working)."""
from __future__ import annotations

import time

import pytest

from packages.runs import task_binding
from packages.runs.models import RunRecord, RunState
from packages.runs.recovery import RecoveryService
from tasks import run_lease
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
@pytest.mark.parametrize("status", [TaskStatus.WONT_DO, TaskStatus.DONE, None])
@pytest.mark.parametrize("state", [RunState.QUEUED, RunState.RETRYING])
async def test_a_leftover_run_is_cancelled(tmp_path, status, state):
    async with sqlite_pair(tmp_path) as (store, _):
        task_id = (await _task(store, status)).task_id if status else "task_deleted"
        runs = task_binding.run_store_for(store)
        run = await runs.create(RunRecord(task_id=task_id, state=state))

        report = await RecoveryService(store).tick(now=time.time() + LATER)

        assert report.settled == [run.run_id]
        stored = await runs.get(run.run_id)
        # Never through "running": no agent worked, and the page would say one did.
        assert stored.state is RunState.CANCELLED and stored.started_at is None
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
        failed = await runs.create(RunRecord(  # a retry resumes this run
            task_id=(await _task(store, TaskStatus.FAILED)).task_id, state=RunState.RETRYING))
        closed = await runs.create(RunRecord(
            task_id=(await _task(store, TaskStatus.WONT_DO)).task_id, state=RunState.RETRYING))
        service = RecoveryService(store)

        assert (await service.tick()).settled == []  # just changed: its writer may still be busy
        assert (await service.tick(now=time.time() + LATER)).settled == [closed.run_id]
        for run in (open_run, child, failed):
            assert (await runs.get(run.run_id)).state is RunState.RETRYING


@pytest.mark.anyio
@pytest.mark.parametrize("still_held", [True, False])
async def test_a_run_whose_task_is_retried_meanwhile_is_not_settled(tmp_path, monkeypatch, still_held):
    """A dispatcher takes the lease some time before it writes its token to the run."""
    async with sqlite_pair(tmp_path) as (store, _):
        runs = task_binding.run_store_for(store)
        task = await _task(store, TaskStatus.WONT_DO)
        run = await runs.create(RunRecord(task_id=task.task_id, state=RunState.RETRYING))
        service = RecoveryService(store)
        composition_owned = service._composition_owned

        async def retried_after_the_checks(checked):
            owned = await composition_owned(checked)
            task.status = TaskStatus.TODO
            await store.update(task)
            if still_held:
                assert await service._lease.acquire(task.task_id, "dispatcher", 9e9)
            return owned

        monkeypatch.setattr(service, "_composition_owned", retried_after_the_checks)
        assert (await service.tick(now=time.time() + LATER)).settled == []
        assert (await runs.get(run.run_id)).state is RunState.RETRYING


@pytest.mark.anyio
async def test_a_dispatcher_paused_before_it_writes_its_token_keeps_its_run(tmp_path, monkeypatch):
    """The task still looks closed and the run untouched, so only the lease protects the claim."""
    async with sqlite_pair(tmp_path) as (store, _):
        runs = task_binding.run_store_for(store)
        task = await _task(store, TaskStatus.WONT_DO)
        old = time.time() - LATER
        run = await runs.create(RunRecord(task_id=task.task_id, state=RunState.RETRYING,
                                          created_at=old, updated_at=old))
        task.current_run_id = run.run_id
        seen = []

        async def recovery_runs_now():  # awaited by _open_run between the claim and the token
            assert (await runs.get(run.run_id)).lease_token is None
            seen.append((await RecoveryService(store).tick()).settled)
            return {}

        monkeypatch.setattr(task_binding.skill_versions, "resolve_skill_versions_async",
                            recovery_runs_now)
        assert await run_lease.claim_task_run_token(store, task.task_id)
        binding = await task_binding.bind(store, task)
        try:
            assert seen == [[]]
            assert binding.run_id == run.run_id
            assert (await runs.get(run.run_id)).state is RunState.STARTING
        finally:
            await binding.heartbeat.stop()
            await run_lease.release_task_run(store, task.task_id)


@pytest.mark.anyio
async def test_settling_gives_the_task_lease_back(tmp_path):
    async with sqlite_pair(tmp_path) as (store, _):
        runs = task_binding.run_store_for(store)
        task = await _task(store, TaskStatus.WONT_DO)
        run = await runs.create(RunRecord(task_id=task.task_id, state=RunState.RETRYING))
        service = RecoveryService(store)

        assert (await service.tick(now=time.time() + LATER)).settled == [run.run_id]
        assert await service._lease.acquire(task.task_id, "dispatcher", 60)


@pytest.mark.anyio
async def test_a_leftover_behind_a_full_page_is_reached(tmp_path, monkeypatch):
    monkeypatch.setattr("packages.runs.recovery._SCAN_LIMIT", 2)
    async with sqlite_pair(tmp_path) as (store, _):
        runs = task_binding.run_store_for(store)
        old = await runs.create(RunRecord(task_id="gone", state=RunState.RETRYING, created_at=1.0))
        for _n in range(3):
            await runs.create(RunRecord(
                task_id=(await _task(store, TaskStatus.TODO)).task_id, state=RunState.RETRYING))
        service = RecoveryService(store)

        settled = [r for _n in range(3) for r in (await service.tick(now=time.time() + LATER)).settled]

        assert settled == [old.run_id]
