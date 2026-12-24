"""Closing a running task as Won't Do stops its run, and the run's late result does not reopen it."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from packages.runs import api as runs_api
from packages.runs import task_binding
from packages.runs.models import RunRecord, RunState
from packages.runs.recovery import RecoveryService
from packages.runs.tree import cancel_tree
from tasks import api
from tasks.models import TaskStatus, TaskUpdateRequest
from tests._runs_task_fixtures import (
    FakeRuntime, coordinator, ok_result, queued_task, reset_process_state, sqlite_pair, start_dead_worker,
)

USER = {"id": "o@x.com", "email": "o@x.com", "role": "admin"}


@pytest.fixture(autouse=True)
def _process(monkeypatch):
    reset_process_state(monkeypatch)
    monkeypatch.setenv("RUNS_LEDGER_ENABLED", "true")
    monkeypatch.setenv("RUNS_LEASE_TTL_SEC", "10")


async def _patch(store, task_id: str, status: str) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(api, "get_task_store", lambda: store)
        await api.update_task(task_id, TaskUpdateRequest(status=status), SimpleNamespace(), USER)


@pytest.mark.anyio
async def test_closing_a_running_task_stops_the_work(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNS_LEASE_RENEW_SEC", "1")
    async with sqlite_pair(tmp_path) as (worker, web):
        task = await queued_task(worker)

        async def long_work(spec):
            await _patch(web, task.task_id, "wont_do")
            await asyncio.sleep(30)

        started = time.monotonic()
        await coordinator(worker, FakeRuntime(long_work)).execute(task.task_id)
        assert time.monotonic() - started < 10
        saved = await web.get(task.task_id)
        assert saved.status is TaskStatus.WONT_DO and not saved.pending_agent_run
        run = await task_binding.run_store_for(web).get(saved.current_run_id)
        assert run.state is RunState.CANCELLED


@pytest.mark.anyio
@pytest.mark.parametrize("succeeds", [True, False])
async def test_work_that_ends_before_the_next_heartbeat_does_not_reopen_it(tmp_path, monkeypatch, succeeds):
    monkeypatch.setenv("RUNS_LEASE_RENEW_SEC", "5")
    async with sqlite_pair(tmp_path) as (worker, web):
        task = await queued_task(worker)

        async def quick_work(spec):
            await _patch(web, task.task_id, "wont_do")
            if not succeeds:
                raise RuntimeError("failed after it was closed")
            return ok_result(task.task_id)

        await coordinator(worker, FakeRuntime(quick_work)).execute(task.task_id)
        saved = await web.get(task.task_id)
        assert saved.status is TaskStatus.WONT_DO and not saved.pending_agent_run


@pytest.mark.anyio
async def test_a_closed_task_can_be_reopened_and_runs_again(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNS_LEASE_RENEW_SEC", "5")
    async with sqlite_pair(tmp_path) as (worker, web):
        task = await queued_task(worker)

        async def closed(spec):
            await _patch(web, task.task_id, "wont_do")
            return ok_result(task.task_id)

        await coordinator(worker, FakeRuntime(closed)).execute(task.task_id)
        await _patch(web, task.task_id, "in_progress")

        async def works(spec):
            return ok_result(task.task_id)

        await coordinator(worker, FakeRuntime(works)).execute(task.task_id)
        assert (await web.get(task.task_id)).status is not TaskStatus.WONT_DO


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["todo", "in_progress"])
@pytest.mark.parametrize("renew_s", ["1", "5"])
@pytest.mark.parametrize("ledger", ["true", "false"])
async def test_reopening_while_the_old_run_still_works_wins(tmp_path, monkeypatch, status, renew_s, ledger):
    monkeypatch.setenv("RUNS_LEASE_RENEW_SEC", renew_s)
    async with sqlite_pair(tmp_path) as (worker, web):
        task = await queued_task(worker)
        if ledger == "false":  # an unfinished run from when the ledger was on
            runs = task_binding.run_store_for(worker)
            task.current_run_id = (await runs.create(RunRecord(task_id=task.task_id))).run_id
            await worker.update(task)
            monkeypatch.setenv("RUNS_LEDGER_ENABLED", "false")

        async def closed_then_reopened(spec):
            await _patch(web, task.task_id, "wont_do")
            await _patch(web, task.task_id, status)
            if renew_s == "1":
                await asyncio.sleep(3)  # past a heartbeat, which sees the stop
            return ok_result(task.task_id)

        await coordinator(worker, FakeRuntime(closed_then_reopened)).execute(task.task_id)
        saved = await web.get(task.task_id)
        assert saved.status.value == status and saved.pending_agent_run

        async def works(spec):
            return ok_result(task.task_id)

        second = FakeRuntime(works)
        await coordinator(worker, second).execute(task.task_id)
        assert second.calls == 1
        assert (await web.get(task.task_id)).status not in (TaskStatus.WONT_DO, TaskStatus.IN_PROGRESS)


@pytest.mark.anyio
async def test_a_task_reopened_after_its_worker_died_is_not_cancelled_again(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    monkeypatch.setenv("RUNS_RETRY_BACKOFF_BASE_SEC", "0")
    async with sqlite_pair(tmp_path) as (worker, web):
        task = await queued_task(worker)
        job, finish, binding = await start_dead_worker(worker, task)
        await _patch(web, task.task_id, "wont_do")
        await _patch(web, task.task_id, "todo")
        await RecoveryService(web).tick(now=time.time() + 3600)
        reopened = await web.get(task.task_id)
        assert reopened.current_run_id is None and reopened.pending_agent_run
        old = await task_binding.run_store_for(web).get(binding.run_id)
        assert old.state is RunState.CANCELLED
        finish.set()
        await job
        assert (await web.get(task.task_id)).status is TaskStatus.TODO


@pytest.mark.anyio
async def test_a_cancel_that_did_not_close_the_task_keeps_a_finished_result(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNS_LEASE_RENEW_SEC", "5")
    async with sqlite_pair(tmp_path) as (worker, web):
        task = await queued_task(worker)

        async def cancelled_late(spec):
            runs = task_binding.run_store_for(web)
            run_id = (await web.get(task.task_id)).current_run_id
            await cancel_tree(runs, run_id, reason="budget", actor="system:budget", task_store=web)
            return ok_result(task.task_id)

        await coordinator(worker, FakeRuntime(cancelled_late)).execute(task.task_id)
        assert (await web.get(task.task_id)).status is not TaskStatus.WONT_DO


@pytest.mark.anyio
async def test_retrying_the_run_of_a_closed_task_keeps_the_new_run(tmp_path, monkeypatch):
    async with sqlite_pair(tmp_path) as (worker, web):
        runs = task_binding.run_store_for(web)
        task = await queued_task(web)
        old = await runs.create(RunRecord(task_id=task.task_id))
        task.current_run_id, task.status, task.pending_agent_run = old.run_id, TaskStatus.WONT_DO, False
        await web.update(task)
        monkeypatch.setattr(runs_api, "get_task_store", lambda: web)
        new = RunRecord(task_id=task.task_id)
        await runs_api._requeue(runs, task, new, SimpleNamespace(actor="o@x.com"))
        saved = await web.get(task.task_id)
        assert saved.current_run_id == new.run_id and saved.pending_agent_run
