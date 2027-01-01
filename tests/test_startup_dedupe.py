"""The clean-up at the start of the server deletes repeats, and never the last open task."""
from __future__ import annotations

import pytest

from tasks.models import Task, TaskStatus
from tasks.startup_dedupe import delete_repeated_tasks
from tasks.store import TaskStore

pytestmark = pytest.mark.asyncio


async def _left(*tasks: Task) -> set[str]:
    """Store the tasks, the first one oldest, and return the ids that are left after the clean-up."""
    store = TaskStore()
    for age, task in enumerate(tasks):
        task.created_at = 1_000.0 + age
        store._mem[task.task_id] = task.model_dump(mode="json")
    assert await delete_repeated_tasks(store) == (len(tasks) - len(store._mem), len(tasks))
    return set(store._mem)


def _task(status: TaskStatus = TaskStatus.TODO, **more) -> Task:
    return Task(**{"owner_id": "system", "title": "company:shop:trend-watch", "source": "scheduler",
                   "status": status, **more})


@pytest.mark.parametrize("closed", [TaskStatus.WONT_DO, TaskStatus.DONE, TaskStatus.FAILED])
@pytest.mark.parametrize("waits", [TaskStatus.TODO, TaskStatus.BLOCKED])
async def test_a_closed_copy_does_not_delete_the_open_task(closed, waits):
    kept, copy = _task(waits, source_run_id="job_1"), _task(closed, source_run_id="job_2")
    assert await _left(kept, copy) == {kept.task_id, copy.task_id}


@pytest.mark.parametrize("newer", [TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.IN_REVIEW])
async def test_an_older_waiting_repeat_of_open_work_is_deleted(newer):
    old, closed, new = _task(), _task(TaskStatus.WONT_DO), _task(newer)
    assert await _left(old, closed, new) == {closed.task_id, new.task_id}


async def test_an_open_repeat_is_found_behind_a_newer_closed_copy():
    old, new, closed = _task(), _task(), _task(TaskStatus.WONT_DO)
    assert await _left(old, new, closed) == {new.task_id, closed.task_id}


async def test_running_work_other_sources_and_runs_of_one_schedule_stay():
    tasks = [_task(TaskStatus.IN_PROGRESS), _task(source="ceo_direct"),
             _task(title="x", source_run_id="job_1"), _task(title="x", source_run_id="job_1"), _task()]
    assert await _left(*tasks) == {t.task_id for t in tasks}


async def test_one_task_per_source_id():
    old, new = _task(title="a", source_id="o/r#1"), _task(title="b", source_id="o/r#1")
    assert await _left(old, new) == {new.task_id}


async def test_running_work_is_kept_although_its_source_has_a_newer_task():
    running, new = _task(TaskStatus.IN_PROGRESS, title="a", source_id="o/r#1"), _task(title="b", source_id="o/r#1")
    assert await _left(running, new) == {running.task_id, new.task_id}
