"""A failed task is tried again without a person (tasks/failed_retry.py), by the store's reconciler."""
from __future__ import annotations

import time

import pytest

from tasks import failed_retry, review_autopilot as ra
from tasks.models import Task, TaskStatus
from tasks.service import TaskWorkflowService
from tasks.store import TaskStore
from tests._runs_task_fixtures import sqlite_pair

HOUR = 3600


@pytest.fixture
def store(monkeypatch) -> TaskStore:
    from packages.config import settings

    monkeypatch.setattr(settings, "agency_full_autonomy_raw", "true")
    return TaskStore()


async def _failed(store: TaskStore, hours_ago: float, *, by: str = "system:coordinator", **kw) -> str:
    task = Task(**{"owner_id": "o@x.com", "title": "Fix the cart total", "agent_id": "agent_4a117aa435edac28",
                   "status": TaskStatus.IN_PROGRESS, "error_message": "boom", **kw})
    TaskWorkflowService(store=store).transition(task, TaskStatus.FAILED, actor=by, message="failed")
    await store.create(task)
    _age(store, task.task_id, hours_ago)
    return task.task_id


def _age(store: TaskStore, task_id: str, hours: float) -> None:
    store._mem[task_id]["updated_at"] = time.time() - hours * HOUR


async def test_a_failed_task_is_queued_again_with_its_reason(store):
    task_id = await _failed(store, 0.05)
    assert await store.reconcile_stranded_tasks() == 1
    task = await store.get(task_id)
    assert task.status is TaskStatus.TODO and task.pending_agent_run and task.error_message is None
    assert any(e.event_type == failed_retry.RETRIED and "1 of 5" in e.message and "boom" in e.message
               for e in task.execution_log)


async def test_it_waits_longer_each_time_and_nothing_else_retries_it_sooner(store):
    """Everything that retries runs together: the reconciler used up the tries before the long waits began."""
    task_id = await _failed(store, 0)
    workflow = TaskWorkflowService(store=store)

    async def passes() -> TaskStatus:
        await store.reconcile_stranded_tasks()
        await ra.run_review_autopilot(store)
        return (await store.get(task_id)).status

    for wait in (2 / 60, 10 / 60, 1, 2, 4):
        _age(store, task_id, wait * 0.9)
        assert await passes() is TaskStatus.FAILED
        _age(store, task_id, wait * 1.1)
        assert await passes() is TaskStatus.TODO
        task = await store.get(task_id)
        workflow.transition(task, TaskStatus.IN_PROGRESS, actor="agent:dev", message="running")
        workflow.transition(task, TaskStatus.FAILED, actor="agent:dev", message="failed again")
        await store.update(task)
    _age(store, task_id, 1000)
    assert await passes() is TaskStatus.FAILED


@pytest.mark.parametrize("kw", [
    {"by": "sam@example.com"}, {"source": "portfolio"}, {"auto_retry_count": 5},
    {"title": "Buy more credits for the API"}, {"title": "Buy a domain", "execution_approved": True},
])
async def test_these_are_left_alone(store, kw):
    task_id = await _failed(store, 100, **kw)
    await store.reconcile_stranded_tasks()
    assert (await store.get(task_id)).status is TaskStatus.FAILED


@pytest.mark.parametrize("copy, retried", [({}, False), ({"owner_id": "b@x.com"}, True), ({"company_id": "c2"}, True)])
async def test_a_newer_copy_replaces_a_failed_one(store, copy, retried):
    old = await _failed(store, 100, title="company:x:trend-watch", created_at=time.time() - 100 * HOUR)
    await store.create(Task(**{"owner_id": "o@x.com", "title": "company:x:trend-watch", "agent_id": "dev", **copy}))
    for i in range(210):  # the copy does not have to be among the newest
        await store.create(Task(owner_id="o@x.com", title=f"t{i}", agent_id="dev", status=TaskStatus.DONE))
    await store.reconcile_stranded_tasks()
    assert ((await store.get(old)).status is TaskStatus.TODO) is retried


async def test_only_a_few_are_queued_at_once_the_oldest_first(store):
    ids = [await _failed(store, 10 + i, title=f"Fix page {'abcde'[i]}") for i in range(5)]
    assert await store.reconcile_stranded_tasks() == 3
    assert [(await store.get(i)).status is TaskStatus.TODO for i in ids] == [False, False, True, True, True]


async def test_a_task_that_runs_right_now_is_not_queued(store):
    task_id = await _failed(store, 10)
    assert await store.reconcile_stranded_tasks(active_task_ids={task_id}) == 0


async def test_the_database_finds_the_same_tasks(tmp_path):
    mine = Task(owner_id="o", title="a", status=TaskStatus.FAILED, auto_retry_count=4, created_at=1.0)
    async with sqlite_pair(tmp_path) as (store, _):
        for task in (mine, Task(owner_id="o", title="b", status=TaskStatus.FAILED, auto_retry_count=5),
                     Task(owner_id="o", title="c", status=TaskStatus.DONE), Task(owner_id="x", title="a")):
            await store.create(task)
        assert [t.title async for t in store.failed_tasks(below_retries=5)] == ["a"]
        assert not await store.has_newer_copy(mine)
        await store.create(Task(owner_id="o", title="a"))
        assert await store.has_newer_copy(mine)


@pytest.mark.parametrize("database", [False, True])
async def test_tasks_that_are_never_due_do_not_hide_the_others(store, tmp_path, database):
    async with sqlite_pair(tmp_path) as (db, _):
        store = db if database else store
        for i in range(205):
            await store.create(Task(owner_id="o", title=f"Buy domain {i}", agent_id="a", status=TaskStatus.FAILED,
                                    tags=["risk:spend"]))
        wanted = await store.create(Task(owner_id="o", title="Fix the cart total", agent_id="a", status=TaskStatus.FAILED))
        found = await failed_retry._find_due(store, 5, set(), time.time() + 100 * HOUR)
        assert [t.task_id for t in found] == [wanted.task_id]


@pytest.mark.parametrize("saved_again", [False, True])
async def test_an_interrupted_task_is_found_however_its_time_is_stored(tmp_path, saved_again):
    async with sqlite_pair(tmp_path) as (store, _):
        task = await store.create(Task(owner_id="o", title="a", status=TaskStatus.IN_PROGRESS, pending_agent_run=False))
        if saved_again:  # SQLite then keeps the time as text
            await store.update(task)
            assert isinstance((await store.get_with_version(task.task_id))[1], str)
        assert await store.reconcile_stranded_tasks() == 0
        assert await store.reconcile_stranded_tasks(stale_threshold_s=-60) == 1


async def test_a_page_of_invalid_records_does_not_end_the_search(tmp_path):
    async with sqlite_pair(tmp_path) as (store, _):
        for i in range(4):
            task = await store.create(Task(owner_id="o", title=f"t{i}", status=TaskStatus.FAILED))
            if i < 3:
                await store._collection.update_one({"task_id": task.task_id}, {"$set": {"priority": "nonsense"}})
                await store._collection.update_one({"task_id": task.task_id}, {"$set": {"updated_at": "2026-01-01"}})
        assert [t.title async for t in store.failed_tasks(below_retries=5, page=2)] == ["t3"]
