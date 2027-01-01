"""The agency's own ranking decides which scheduled task runs first (tasks/automation.py)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tasks.automation import TaskAutomationService
from tasks.models import TaskPriority
from tasks.store import TaskStore


def _job(name: str, tags: list[str]) -> SimpleNamespace:
    return SimpleNamespace(job_id=f"job-{name}", name=name, cron="* * * * *", instruction=name, tags=tags)


@pytest.mark.parametrize("tags, expected", [
    (["agency", "priority-1"], TaskPriority.HIGH), (["priority-2"], TaskPriority.HIGH),
    (["priority-0"], TaskPriority.MEDIUM), (["priority-3"], TaskPriority.MEDIUM), (["priority-8"], TaskPriority.MEDIUM),
    ([], TaskPriority.MEDIUM), (["priority-high"], TaskPriority.MEDIUM), (["priority-"], TaskPriority.MEDIUM),
])
async def test_the_rank_becomes_the_task_priority(tags, expected):
    task = await TaskAutomationService(store=TaskStore()).handle_scheduled_job(_job("Fix the login test", tags))
    assert task.priority is expected


async def test_urgent_agency_work_is_picked_up_first():
    store = TaskStore()
    service = TaskAutomationService(store=store)
    await service.handle_scheduled_job(_job("Write the release notes", ["priority-8"]))
    first = await service.handle_scheduled_job(_job("Repair the failing payment test", ["priority-1"]))
    for task in await store.list_all():
        task.pending_agent_run = True
        await store.update(task)
    assert [t.task_id for t in await store.list_pending(limit=1)] == [first.task_id]
