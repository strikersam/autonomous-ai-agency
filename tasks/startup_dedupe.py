"""Delete tasks that were made twice, once when the server starts."""
from __future__ import annotations

from tasks.automation import other_run_of_same_schedule
from tasks.models import Task, TaskStatus
from tasks.store import TaskStore, get_task_store

_PENDING = (TaskStatus.TODO, TaskStatus.BLOCKED)
_CLOSED = (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.WONT_DO)


async def delete_repeated_tasks(store: TaskStore | None = None) -> tuple[int, int]:
    """Delete repeats and return how many went, and how many tasks were looked at.

    A repeat has the ``source_id`` of a newer task, or waits although a newer task with the same
    title and source is open. A closed copy does not count: its removal as a repeat once took the
    last open task with it (2027-01-01). A running task is never deleted.
    """
    store = store or get_task_store()
    tasks = await store.list_all(limit=10_000)  # newest first
    seen_source: set[str | None] = set()
    newest_open: dict[tuple[str, str], Task] = {}
    deleted = 0
    for task in tasks:
        running = task.status is TaskStatus.IN_PROGRESS
        if task.source_id in seen_source and not running:
            await store.delete(task.task_id)
            deleted += 1
            continue
        if task.source_id:
            seen_source.add(task.source_id)
        key = (task.title, task.source or "")
        newer = newest_open.get(key)
        if newer and task.status in _PENDING and not other_run_of_same_schedule(task, newer):
            await store.delete(task.task_id)
            deleted += 1
        elif task.status not in _CLOSED:
            newest_open[key] = task
    return deleted, len(tasks)
