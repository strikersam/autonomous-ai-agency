"""Closing a running task as Won't Do stops its run, and the run's late result does not reopen it."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from packages.runs import task_binding
from packages.runs.models import RunState
from tasks import api
from tasks.models import TaskStatus, TaskUpdateRequest
from tests._runs_task_fixtures import FakeRuntime, coordinator, ok_result, queued_task, reset_process_state, sqlite_pair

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
