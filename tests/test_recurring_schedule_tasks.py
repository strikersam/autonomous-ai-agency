"""A recurring schedule makes a new task per run, not one task for ever."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tasks.automation import TaskAutomationService
from tasks.models import TaskStatus
from tasks.store import TaskStore

pytestmark = pytest.mark.asyncio


def _job(last_run: str, *tags: str, job_id: str = "job_1") -> SimpleNamespace:
    return SimpleNamespace(job_id=job_id, name="company:shop:trend-watch", instruction="Look for trends",
                           cron="0 */6 * * *", last_run=last_run, tags=list(tags))


@pytest.fixture
def automation() -> TaskAutomationService:
    return TaskAutomationService(store=TaskStore())


async def _stored(automation) -> set[str]:
    """What is really saved: create_task returns a task even when the store kept an older one."""
    return {t.task_id for t in await automation.store.list_all()}


async def _finish(automation, task, status=TaskStatus.DONE) -> None:
    task.status = status
    await automation.store.update(task)


@pytest.mark.parametrize("ended", [TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.WONT_DO])
async def test_the_next_run_makes_a_new_task(automation, ended):
    first = await automation.handle_scheduled_job(_job("2026-12-26T06:00:00Z"))
    await _finish(automation, first, ended)

    second = await automation.handle_scheduled_job(_job("2026-12-26T12:00:00Z"))

    assert second.task_id != first.task_id and second.status is TaskStatus.TODO
    assert await _stored(automation) == {first.task_id, second.task_id}


async def test_a_task_from_before_the_fix_does_not_stop_the_schedule(automation):
    old = await automation.handle_scheduled_job(_job("2026-12-26T06:00:00Z"))
    old.source_id = "job_1"
    await _finish(automation, old)

    new = await automation.handle_scheduled_job(_job("2026-12-26T12:00:00Z"))
    assert await _stored(automation) == {old.task_id, new.task_id}


@pytest.mark.parametrize("still", [TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.IN_REVIEW, TaskStatus.BLOCKED])
async def test_runs_do_not_pile_up_while_one_is_open(automation, still):
    first = await automation.handle_scheduled_job(_job("2026-12-26T06:00:00Z"))
    await _finish(automation, first, still)

    assert await automation.handle_scheduled_job(_job("2026-12-26T12:00:00Z")) is None
    other = await automation.handle_scheduled_job(_job("2026-12-26T12:00:00Z", job_id="job_2"))
    assert await _stored(automation) == {first.task_id, other.task_id}  # another schedule is not held up


async def test_two_processes_firing_the_same_run_make_one_task(automation):
    first = await automation.handle_scheduled_job(_job("2026-12-26T06:00:00Z"))
    await _finish(automation, first)
    await automation.handle_scheduled_job(_job("2026-12-26T06:00:01Z"))
    assert await _stored(automation) == {first.task_id}


async def test_a_run_once_job_still_makes_one_task(automation):
    first = await automation.handle_scheduled_job(_job("2026-12-26T06:00:00Z", "run-once"))
    await _finish(automation, first)
    await automation.handle_scheduled_job(_job("2026-12-26T12:00:00Z", "run-once"))
    assert await _stored(automation) == {first.task_id}
