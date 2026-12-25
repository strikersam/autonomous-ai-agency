"""Self-heal leaves a task that is still running alone.

It moved every task IN_PROGRESS for over 30 minutes back to TODO without asking
whether it was still running; on the operator's home PC a healthy task runs far
longer than that, and the pulled task kept holding the only dispatch slot
(2026-12-14).
"""

from __future__ import annotations

import time

import pytest

import tasks.store as ts
from services.self_heal import _heal_stuck_tasks
from tasks.models import Task, TaskStatus
from tasks.store import TaskStore


async def _stuck_task(store: TaskStore) -> Task:
    task = Task(owner_id="user1", title="Long local run", status=TaskStatus.IN_PROGRESS)
    task.started_at = time.time() - 3600
    await store.create(task)
    return task


@pytest.mark.asyncio
async def test_task_holding_a_live_run_lease_is_not_moved(monkeypatch):
    store = TaskStore()
    task = await _stuck_task(store)

    async def _live(task_id: str) -> bool:
        return task_id == task.task_id

    monkeypatch.setattr(store, "_run_lease_live", _live)
    monkeypatch.setattr(ts, "get_task_store", lambda: store)

    result = await _heal_stuck_tasks()

    assert result["moved"] == 0
    assert (await store.get(task.task_id)).status is TaskStatus.IN_PROGRESS


@pytest.mark.asyncio
async def test_task_without_a_live_lease_is_still_moved(monkeypatch):
    store = TaskStore()
    task = await _stuck_task(store)

    async def _dead(task_id: str) -> bool:
        return False

    monkeypatch.setattr(store, "_run_lease_live", _dead)
    monkeypatch.setattr(ts, "get_task_store", lambda: store)

    result = await _heal_stuck_tasks()

    assert result["moved"] == 1
    moved = await store.get(task.task_id)
    assert moved.status is TaskStatus.TODO
    assert moved.pending_agent_run is True


@pytest.mark.asyncio
async def test_a_task_waiting_for_its_next_run_keeps_its_place_in_the_queue(monkeypatch):
    """Sent back for another run, it still carries the start time of the run before.

    That made it look stuck, and moving it renewed ``updated_at``: the task that had waited
    longest went behind every newer one, again and again (2026-12-25).
    """
    store = TaskStore()
    waiting = await _stuck_task(store)
    waiting.pending_agent_run = True
    await store.update(waiting)
    newer = Task(owner_id="user1", title="Newer work", status=TaskStatus.TODO, pending_agent_run=True)
    await store.create(newer)

    async def _dead(task_id: str) -> bool:
        return False

    monkeypatch.setattr(store, "_run_lease_live", _dead)
    monkeypatch.setattr(ts, "get_task_store", lambda: store)

    assert (await _heal_stuck_tasks())["moved"] == 0
    assert (await store.get(waiting.task_id)).status is TaskStatus.IN_PROGRESS
    assert [t.title for t in await store.list_pending()] == ["Long local run", "Newer work"]


@pytest.mark.asyncio
@pytest.mark.parametrize("waits_for", [{"requires_approval": True}, {"waiting_on_children": True}],
                         ids=["approval", "subtasks"])
async def test_a_task_that_waits_on_purpose_is_not_queued(monkeypatch, waits_for):
    """The reconciler leaves these alone; self-heal queued them, so a parent could start before its subtasks."""
    store = TaskStore()
    task = await _stuck_task(store)
    for name, value in waits_for.items():
        setattr(task, name, value)
    await store.update(task)

    async def _dead(task_id: str) -> bool:
        return False

    monkeypatch.setattr(store, "_run_lease_live", _dead)
    monkeypatch.setattr(ts, "get_task_store", lambda: store)

    assert (await _heal_stuck_tasks())["moved"] == 0
    assert (await store.get(task.task_id)).pending_agent_run is False
