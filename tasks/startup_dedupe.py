"""Delete tasks that were made twice: when the server starts, and in every self-heal round."""
from __future__ import annotations

from typing import Iterable

from tasks.automation import other_run_of_same_schedule
from tasks.models import Task, TaskStatus
from tasks.store import TaskStore, get_task_store

_PENDING = (TaskStatus.TODO, TaskStatus.BLOCKED)
_CLOSED = (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.WONT_DO)


def _worth_keeping(task: Task) -> tuple[int, float]:
    """Sort key: running, then done, then open, then failed or declined; the oldest first."""
    rank = {TaskStatus.IN_PROGRESS: 0, TaskStatus.DONE: 1, TaskStatus.FAILED: 3, TaskStatus.WONT_DO: 3}
    return rank.get(task.status, 2), task.created_at if isinstance(task.created_at, (int, float)) else 0.0


async def _delete_if_unchanged(store: TaskStore, task: Task) -> bool:
    """Delete *task* unless it changed since the list was read: an agent may have started it."""
    now = await store.get(task.task_id)
    return now is not None and now.status == task.status and bool(await store.delete(task.task_id))


async def delete_source_repeats(store: TaskStore, tasks: Iterable[Task]) -> set[str]:
    """Keep one task per ``source_id`` and return the ids of the deleted ones.

    A failed or declined copy never replaces an open task, and a running task always stays.
    """
    kept: set[str] = set()
    deleted: set[str] = set()
    for task in sorted((t for t in tasks if t.source_id), key=_worth_keeping):
        if task.source_id not in kept or task.status == TaskStatus.IN_PROGRESS:
            kept.add(task.source_id)
        elif await _delete_if_unchanged(store, task):
            deleted.add(task.task_id)
    return deleted


async def delete_repeated_tasks(store: TaskStore | None = None) -> tuple[int, int]:
    """Delete repeats and return how many went, and how many tasks were looked at.

    Besides repeats of one ``source_id``, a task goes that waits although a newer one with the same
    title and source is open. A closed copy does not count: its removal as a repeat once took the
    last open task with it (2027-01-01).
    """
    store = store or get_task_store()
    tasks = await store.list_all(limit=10_000)  # newest first
    gone = await delete_source_repeats(store, tasks)
    newest_open: dict[tuple[str, str], Task] = {}
    for task in tasks:
        if task.task_id in gone:
            continue
        key = (task.title, task.source or "")
        newer = newest_open.get(key)
        if newer and task.status in _PENDING and not other_run_of_same_schedule(task, newer):
            if await _delete_if_unchanged(store, task):
                gone.add(task.task_id)
        elif task.status not in _CLOSED:
            newest_open[key] = task
    return len(gone), len(tasks)
