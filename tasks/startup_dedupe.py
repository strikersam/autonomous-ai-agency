"""Delete tasks that were made twice: when the server starts, and in every self-heal round."""
from __future__ import annotations

from typing import Callable, Iterable

from tasks.automation import other_run_of_same_schedule
from tasks.models import Task, TaskStatus
from tasks.run_lease import claim_task_run, release_task_run
from tasks.store import TaskStore, get_task_store

_PENDING = (TaskStatus.TODO, TaskStatus.BLOCKED)
_CLOSED = (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.WONT_DO)


def _worth_keeping(task: Task) -> tuple[int, float]:
    """Sort key: running, then done, then open, then failed or declined; the oldest first."""
    rank = {TaskStatus.IN_PROGRESS: 0, TaskStatus.DONE: 1, TaskStatus.FAILED: 3, TaskStatus.WONT_DO: 3}
    return rank.get(task.status, 2), task.created_at if isinstance(task.created_at, (int, float)) else 0.0


async def _delete_repeat(store: TaskStore, task: Task, better: Task,
                         still_better: Callable[[Task], bool]) -> bool:
    """Delete *task*, unless an agent works on it or either copy changed since the list was read.

    The run claims of both copies are held meanwhile, so no process, the separate worker included,
    starts *task*, and no other clean-up deletes *better* because of *task*. Only a running *better*
    may be claimed by someone else: its agent holds that claim, and no clean-up deletes it.
    """
    pair = sorted((task.task_id, better.task_id))  # one order, so one of two clean-ups gets both
    held: list[str] = []
    try:
        for task_id in pair:
            if await claim_task_run(store, task_id):
                held.append(task_id)
        kept = await store.get(better.task_id)
        if task.task_id not in held or kept is None or not still_better(kept):
            return False
        if better.task_id not in held and kept.status != TaskStatus.IN_PROGRESS:
            return False
        now, version = await store.get_with_version(task.task_id)
        return now is not None and now.status == task.status and await store.delete_if(task.task_id, version)
    finally:
        for task_id in held:
            await release_task_run(store, task_id)


async def delete_source_repeats(store: TaskStore, tasks: Iterable[Task]) -> set[str]:
    """Keep one task per ``source_id`` and return the ids of the deleted ones.

    A failed or declined copy never replaces an open task, and a running task always stays.
    """
    kept: dict[str, Task] = {}
    deleted: set[str] = set()
    for task in sorted((t for t in tasks if t.source_id), key=_worth_keeping):
        if task.source_id not in kept or task.status == TaskStatus.IN_PROGRESS:
            kept.setdefault(task.source_id, task)
            continue
        rank = _worth_keeping(task)[0]
        if await _delete_repeat(store, task, kept[task.source_id], lambda now: _worth_keeping(now)[0] <= rank):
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
            if await _delete_repeat(store, task, newer, lambda now: now.status not in _CLOSED):
                gone.add(task.task_id)
        elif task.status not in _CLOSED:
            newest_open[key] = task
    return len(gone), len(tasks)
