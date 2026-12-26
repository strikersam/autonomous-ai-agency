"""A recurring schedule makes a new task per run, not one task for ever."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from tasks.automation import TaskAutomationService, other_run_of_same_schedule
from tasks.models import Task, TaskStatus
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


async def test_runs_that_start_together_make_one_task(automation, monkeypatch):
    first = await automation.handle_scheduled_job(_job("2026-12-26T06:00:00Z"))
    await _finish(automation, first)
    create, both = automation.workflow.create_task, asyncio.Event()
    waiting = []

    async def together(task, **kwargs):  # both have looked for open tasks before either saves
        waiting.append(task)
        if len(waiting) == 2:
            both.set()
        await both.wait()
        return await create(task, **kwargs)

    monkeypatch.setattr(automation.workflow, "create_task", together)
    await asyncio.gather(automation.handle_scheduled_job(_job("2026-12-26T11:59:59Z")),
                         automation.handle_scheduled_job(_job("2026-12-26T12:00:00Z")))
    assert len(waiting) == 2 and len(await _stored(automation)) == 2


async def test_other_work_does_not_hide_an_open_task(automation):
    first = await automation.handle_scheduled_job(_job("2026-12-26T06:00:00Z"))
    for n in range(1100):
        await automation.store.create(Task(owner_id="system", title=f"Other work {n}"))
    assert await automation.handle_scheduled_job(_job("2026-12-26T12:00:00Z")) is None
    assert first.task_id in {t.task_id for t in await automation.store.list_of_schedule("job_1")}


async def test_a_reopened_older_run_also_counts_as_open(automation):
    first = await automation.handle_scheduled_job(_job("2026-12-26T06:00:00Z"))
    await _finish(automation, first)
    second = await automation.handle_scheduled_job(_job("2026-12-26T12:00:00Z"))
    await _finish(automation, second)
    for n in range(60):  # however many runs came after it
        await automation.store.create(Task(owner_id="system", title="watch", source="scheduler",
                                           source_id=f"later-{n}", source_run_id="job_1", status=TaskStatus.FAILED))
    await _finish(automation, first, TaskStatus.TODO)
    assert await automation.handle_scheduled_job(_job("2026-12-26T18:00:00Z")) is None


async def test_a_task_nobody_touched_for_a_week_does_not_stop_the_schedule(automation):
    first = await automation.handle_scheduled_job(_job("2026-12-26T06:00:00Z"))
    first.status, first.updated_at = TaskStatus.IN_REVIEW, time.time() - 8 * 24 * 3600
    automation.store._mem[first.task_id] = first.model_dump(mode="json")  # update() would touch it
    await automation.handle_scheduled_job(_job("2027-01-03T06:00:00Z"))
    assert len(await _stored(automation)) == 2


async def test_the_startup_clean_up_keeps_a_retried_run():
    """An older run that is queued again shares its title with the newer, finished run."""
    def run(job_id, source="scheduler"):
        return Task(owner_id="system", title="trend-watch", source=source, source_run_id=job_id)

    assert other_run_of_same_schedule(run("job_1"), run("job_1"))
    assert not other_run_of_same_schedule(run("job_1"), run("job_2"))
    assert not other_run_of_same_schedule(run(None), run(None))
    assert not other_run_of_same_schedule(run("x", "ceo_direct"), run("x", "ceo_direct"))


async def test_a_run_once_job_still_makes_one_task(automation):
    first = await automation.handle_scheduled_job(_job("2026-12-26T06:00:00Z", "run-once"))
    await _finish(automation, first)
    await automation.handle_scheduled_job(_job("2026-12-26T12:00:00Z", "run-once"))
    assert await _stored(automation) == {first.task_id}
