"""A failed task is tried again without a person (tasks/failed_retry.py)."""
from __future__ import annotations

import time

import pytest

from tasks import failed_retry, review_autopilot as ra
from tasks.models import Task, TaskStatus
from tasks.service import TaskWorkflowService
from tasks.store import TaskStore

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
    task_id = await _failed(store, 1.1)
    result = await ra.run_review_autopilot(store)
    task = await store.get(task_id)
    assert result.retried == 1
    assert task.status is TaskStatus.TODO and task.pending_agent_run and task.error_message is None
    assert any(e.event_type == failed_retry.RETRIED and "1 of 3" in e.message and "boom" in e.message
               for e in task.execution_log)


async def test_it_waits_longer_each_time_and_stops_after_three(store):
    task_id = await _failed(store, 0.9)
    workflow = TaskWorkflowService(store=store)
    assert await failed_retry.retry_failed_tasks(store, workflow) == 0
    for wait in (1, 2, 4):
        _age(store, task_id, wait - 0.1)
        assert await failed_retry.retry_failed_tasks(store, workflow) == 0
        _age(store, task_id, wait + 0.1)
        assert await failed_retry.retry_failed_tasks(store, workflow) == 1
        task = await store.get(task_id)
        workflow.transition(task, TaskStatus.IN_PROGRESS, actor="agent:dev", message="running")
        workflow.transition(task, TaskStatus.FAILED, actor="agent:dev", message="failed again")
        await store.update(task)
    _age(store, task_id, 1000)
    assert await failed_retry.retry_failed_tasks(store, workflow) == 0


@pytest.mark.parametrize("kw", [
    {"by": "sam@example.com"}, {"source": "portfolio"}, {"agent_id": None}, {"auto_retry_count": 5},
    {"title": "Buy more credits for the API"},
])
async def test_these_are_left_alone(store, kw):
    task_id = await _failed(store, 100, **kw)
    await failed_retry.retry_failed_tasks(store, TaskWorkflowService(store=store))
    assert (await store.get(task_id)).status is TaskStatus.FAILED


async def test_a_newer_copy_replaces_a_failed_one(store):
    old = await _failed(store, 100, title="company:x:trend-watch", created_at=time.time() - 100 * HOUR)
    await store.create(Task(owner_id="o@x.com", title="company:x:trend-watch", agent_id="dev"))
    assert await failed_retry.retry_failed_tasks(store, TaskWorkflowService(store=store)) == 0
    assert (await store.get(old)).status is TaskStatus.FAILED


async def test_only_a_few_are_queued_at_once_the_oldest_first(store):
    ids = [await _failed(store, 10 + i, title=f"Fix page {'abcde'[i]}") for i in range(5)]
    assert await failed_retry.retry_failed_tasks(store, TaskWorkflowService(store=store)) == 3
    assert [(await store.get(i)).status is TaskStatus.TODO for i in ids] == [False, False, True, True, True]


async def test_the_autopilot_control_switches_it_off(store, monkeypatch):
    from packages.config import settings

    monkeypatch.setattr(settings, "agency_review_autopilot_raw", "false")
    task_id = await _failed(store, 100)
    await ra.run_review_autopilot(store)
    assert (await store.get(task_id)).status is TaskStatus.FAILED
