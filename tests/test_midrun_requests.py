"""What a person asks for while an agent works on the task survives that run's saves."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import BackgroundTasks

from agents.store import AgentDefinition
from tasks import api, midrun
from tasks.models import CommentAddRequest, TaskComment, TaskStatus
from tasks.service import TaskWorkflowService
from tasks.store import TaskStore
from tests._runs_task_fixtures import (
    FakeRuntime, coordinator, ok_result, queued_task, reset_process_state, sqlite_pair,
)

USER = {"id": "o@x.com", "email": "o@x.com", "role": "admin"}


@pytest.fixture(autouse=True)
def _process(monkeypatch):
    reset_process_state(monkeypatch)


async def _call(store, handler, *args) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(api, "get_task_store", lambda: store)
        await handler(*args)


async def _follow_up(store, task_id: str) -> None:
    await _call(store, api.add_comment, task_id, CommentAddRequest(body="Use the blue logo"),
                SimpleNamespace(), BackgroundTasks(), USER)


async def _retry(store, task_id: str) -> None:
    await _call(store, api.retry_task, task_id, SimpleNamespace(), USER)


async def _run(store, task_id: str) -> None:
    await _call(store, api.run_task, task_id, SimpleNamespace(), BackgroundTasks(), USER)


@pytest.mark.anyio
@pytest.mark.parametrize("ask", [_follow_up, _retry, _run])
@pytest.mark.parametrize("succeeds", [True, False])
async def test_a_request_during_a_run_starts_one_more_run(tmp_path, ask, succeeds):
    async with sqlite_pair(tmp_path) as (worker, web):
        task = await queued_task(worker)

        async def work(spec):
            if runtime.calls > 1:
                return ok_result(task.task_id)
            await ask(web, task.task_id)
            during = await web.get(task.task_id)
            assert during.status is TaskStatus.IN_PROGRESS and during.rerun_requested
            assert await web.count_queued() == 0  # an agent is on it
            if not succeeds:
                raise RuntimeError("failed on its own merits")
            return ok_result(task.task_id)

        runtime = FakeRuntime(work)
        runner = coordinator(worker, runtime)
        await runner.execute(task.task_id)
        saved = await web.get(task.task_id)
        assert saved.pending_agent_run and not saved.rerun_requested
        assert saved.status in {TaskStatus.IN_PROGRESS, TaskStatus.TODO}
        assert [c.body for c in saved.comments if c.author == "o@x.com"] == (
            ["Use the blue logo"] if ask is _follow_up else [])

        await runner.execute(task.task_id)
        last = await web.get(task.task_id)
        assert runtime.calls == 2 and not last.pending_agent_run


@pytest.mark.anyio
async def test_a_reply_during_a_run_is_kept_and_starts_nothing(tmp_path):
    async with sqlite_pair(tmp_path) as (worker, web):
        task = await queued_task(worker)

        async def work(spec):
            stored = await web.get(task.task_id)
            TaskWorkflowService(store=web).add_comment(stored, author="o@x.com", body="Nice")
            await web.update(stored)
            return ok_result(task.task_id)

        await coordinator(worker, FakeRuntime(work)).execute(task.task_id)
        saved = await web.get(task.task_id)
        assert "Nice" in [c.body for c in saved.comments] and not saved.pending_agent_run


@pytest.mark.anyio
async def test_a_request_before_the_agent_starts_working_is_kept():
    """Between taking the task and the agent's start the run saves it twice."""
    store = TaskStore(db=None)
    task = await queued_task(store)
    running = await store.get(task.task_id)
    running.status, running.pending_agent_run = TaskStatus.IN_PROGRESS, False
    await store.update(running)
    await _follow_up(store, task.task_id)

    from tasks import midrun

    await midrun.save_running(store, running)
    saved = await store.get(task.task_id)
    assert saved.rerun_requested and [c.body for c in saved.comments] == ["Use the blue logo"]


@pytest.mark.anyio
async def test_a_request_whose_run_died_only_waits(tmp_path):
    """After a restart no agent has the task, so the board must not say it is running."""
    from tasks.dispatcher import TaskDispatcher
    from tasks.run_lease import claim_task_run, release_task_run

    async with sqlite_pair(tmp_path) as (worker, web):
        task = await queued_task(worker)
        task.status, task.rerun_requested = TaskStatus.IN_PROGRESS, True
        await worker.update(task)
        dispatcher = TaskDispatcher(store=web, workspace_root=str(tmp_path))
        dispatcher.coordinator._active_task_ids.clear()

        assert await claim_task_run(worker, task.task_id)
        dispatcher.coordinator._active_task_ids.clear()  # claimed by another process
        await dispatcher._reconcile()
        assert (await web.get(task.task_id)).rerun_requested  # that run is alive

        await release_task_run(worker, task.task_id)
        await dispatcher._reconcile()
        saved = await web.get(task.task_id)
        assert not saved.rerun_requested and saved.pending_agent_run
        assert await web.count_queued() == 1


@pytest.mark.anyio
async def test_closing_after_a_request_still_lets_a_later_comment_reopen_the_task(tmp_path):
    from tasks.models import TaskUpdateRequest

    async with sqlite_pair(tmp_path) as (worker, web):
        task = await queued_task(worker)

        async def work(spec):
            await _follow_up(web, task.task_id)
            await _call(web, api.update_task, task.task_id, TaskUpdateRequest(status="wont_do"),
                        SimpleNamespace(), USER)
            return ok_result(task.task_id)

        await coordinator(worker, FakeRuntime(work)).execute(task.task_id)
        closed = await web.get(task.task_id)
        assert closed.status is TaskStatus.WONT_DO and not closed.pending_agent_run

        await _follow_up(web, task.task_id)
        reopened = await web.get(task.task_id)
        assert reopened.status is TaskStatus.IN_PROGRESS and reopened.pending_agent_run
        assert [t.task_id for t in await web.list_pending()] == [task.task_id]


@pytest.mark.anyio
@pytest.mark.parametrize("picks_an_agent", [True, False])
async def test_a_comment_while_the_run_starts_reaches_the_agent(tmp_path, monkeypatch, picks_an_agent):
    async with sqlite_pair(tmp_path) as (worker, web):
        task = await queued_task(worker)
        runner = coordinator(worker, runtime := FakeRuntime(None))
        resolve = runner._resolve_agent
        # Choosing an agent saves the task; whether one exists depends on what ran before.
        agents = [AgentDefinition(owner_id="o@x.com", name="Dev")] if picks_an_agent else []
        monkeypatch.setattr(runner.workflow, "_select_agent", AsyncMock(side_effect=lambda _: next(iter(agents), None)))

        async def resolve_slowly(*args, **kwargs):
            await _follow_up(web, task.task_id)
            return await resolve(*args, **kwargs)

        async def work(spec):
            seen.append("Use the blue logo" in str(vars(spec)))
            return ok_result(task.task_id)

        seen: list[bool] = []
        runtime._body = work
        monkeypatch.setattr(runner, "_resolve_agent", resolve_slowly)
        await runner.execute(task.task_id)
        saved = await web.get(task.task_id)
        assert seen == [True] and "Use the blue logo" in [c.body for c in saved.comments]
        assert not saved.pending_agent_run  # that run already answered it


@pytest.mark.anyio
@pytest.mark.parametrize("picks_an_agent", [True, False])
async def test_spending_asked_for_while_the_run_starts_waits_for_a_person(tmp_path, monkeypatch, picks_an_agent):
    async with sqlite_pair(tmp_path) as (worker, web):
        task = await queued_task(worker)
        seen: list[bool] = []

        async def work(spec):
            seen.append("Purchase" in str(vars(spec)))
            return ok_result(task.task_id)

        runner = coordinator(worker, FakeRuntime(work))
        resolve = runner._resolve_agent
        agents = [AgentDefinition(owner_id="o@x.com", name="Dev")] if picks_an_agent else []
        monkeypatch.setattr(runner.workflow, "_select_agent", AsyncMock(side_effect=lambda _: next(iter(agents), None)))

        async def resolve_slowly(*args, **kwargs):
            await _call(web, api.add_comment, task.task_id,
                        CommentAddRequest(body="Purchase a subscription for $100"),
                        SimpleNamespace(), BackgroundTasks(), USER)
            return await resolve(*args, **kwargs)

        monkeypatch.setattr(runner, "_resolve_agent", resolve_slowly)
        await runner.execute(task.task_id)
        saved = await web.get(task.task_id)
        assert seen == [False]
        assert [c.body for c in saved.comments].count("Purchase a subscription for $100") == 1
        assert saved.pending_agent_run and not saved.rerun_requested  # asked for again, through the gate

        monkeypatch.setattr(runner, "_resolve_agent", resolve)
        await runner.execute(task.task_id)
        parked = await web.get(task.task_id)
        assert seen == [False] and parked.requires_approval and not parked.execution_approved


@pytest.mark.anyio
async def test_a_comment_while_a_run_is_put_off_is_kept(tmp_path, monkeypatch):
    async with sqlite_pair(tmp_path) as (worker, web):
        task = await queued_task(worker)

        async def no_brain():
            await _follow_up(web, task.task_id)
            return False

        runner = coordinator(worker, FakeRuntime(None))
        monkeypatch.setattr("tasks.service._brain_is_configured", no_brain)
        await runner.execute(task.task_id)
        saved = await web.get(task.task_id)
        assert saved.pending_agent_run and "Use the blue logo" in [c.body for c in saved.comments]


@pytest.mark.anyio
async def test_clearing_a_dead_request_keeps_a_comment_stored_meanwhile(monkeypatch):
    store = TaskStore(db=None)
    task = await queued_task(store)
    task.rerun_requested = True
    await store.update(task)
    for name in ("get", "get_with_version"):
        read = getattr(store, name)

        async def read_then_comment(task_id, *args, _read=read, **kwargs):
            found = await _read(task_id, *args, **kwargs)
            other = await TaskStore.get(store, task_id)
            other.comments.append(TaskComment(author="o@x.com", body="meanwhile"))
            await store.update(other)
            return found

        monkeypatch.setattr(store, name, read_then_comment)
    await midrun.clear_dead(store, set())
    assert "meanwhile" in [c.body for c in (await TaskStore.get(store, task.task_id)).comments]


@pytest.mark.anyio
async def test_a_comment_on_a_task_at_the_gate_leaves_it_waiting():
    store = TaskStore(db=None)
    task = await queued_task(store)
    task.status, task.pending_agent_run, task.requires_approval = TaskStatus.IN_PROGRESS, False, True
    await store.update(task)
    await _follow_up(store, task.task_id)
    assert not (await store.get(task.task_id)).rerun_requested
    assert await store.count_queued() == 1
