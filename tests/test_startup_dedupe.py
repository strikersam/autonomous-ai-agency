"""The clean-up at the start of the server deletes repeats, and never the last open task."""
from __future__ import annotations

import pytest

from services.self_heal import _heal_task_duplicates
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


@pytest.mark.parametrize(("first", "second", "stays"), [
    ("todo", "todo", 0), ("todo", "wont_do", 0), ("wont_do", "todo", 1), ("failed", "blocked", 1),
    ("in_review", "failed", 0), ("todo", "done", 1), ("done", "todo", 0),
])
@pytest.mark.parametrize("self_heal", [False, True])
async def test_one_task_per_source_id_and_open_work_wins_over_a_declined_copy(
        first, second, stays, self_heal, monkeypatch):
    pair = [_task(TaskStatus(first), title="a", source_id="o/r#1"),
            _task(TaskStatus(second), title="b", source_id="o/r#1")]
    if not self_heal:
        assert await _left(*pair) == {pair[stays].task_id}
        return
    store = TaskStore()
    for age, task in enumerate(pair):
        task.created_at = 1_000.0 + age
        store._mem[task.task_id] = task.model_dump(mode="json")
    monkeypatch.setattr("tasks.store.get_task_store", lambda: store)
    assert (await _heal_task_duplicates())["deleted"] == 1
    assert set(store._mem) == {pair[stays].task_id}


@pytest.mark.parametrize("more", [{}, {"source_id": "o/r#1"}])
async def test_a_task_that_an_agent_starts_meanwhile_is_kept(more):
    class Busy(TaskStore):
        async def list_all(self, **kwargs):
            tasks = await super().list_all(**kwargs)
            for doc in self._mem.values():
                doc["status"] = "in_progress"
            return tasks

    store = Busy()
    for age in (1.0, 2.0):
        task = _task(created_at=age, **more)
        store._mem[task.task_id] = task.model_dump(mode="json")
    assert await delete_repeated_tasks(store) == (0, 2)
    assert len(store._mem) == 2


async def test_running_work_is_kept_and_its_waiting_copy_goes():
    running, new = _task(TaskStatus.IN_PROGRESS, title="a", source_id="o/r#1"), _task(title="b", source_id="o/r#1")
    assert await _left(running, new) == {running.task_id}


async def test_two_running_tasks_of_one_source_both_stay():
    pair = [_task(TaskStatus.IN_PROGRESS, title=t, source_id="o/r#1") for t in "ab"]
    assert await _left(*pair) == {t.task_id for t in pair}


# ── With a separate worker another process changes tasks at the same time ────


def _stored(store: TaskStore, *tasks: Task) -> None:
    for age, task in enumerate(tasks):
        task.created_at = 1_000.0 + age
        store._mem[task.task_id] = task.model_dump(mode="json")


_RULES = pytest.mark.parametrize("more", [{}, {"source_id": "o/r#1"}], ids=["title", "source_id"])


@_RULES
async def test_a_task_that_a_worker_has_just_claimed_is_kept(more, monkeypatch):
    store = TaskStore()
    _stored(store, _task(**more), _task(**more))

    async def _taken(*_args, **_kwargs):
        return None

    monkeypatch.setattr("tasks.run_lease.claim_task_run_token", _taken)
    assert await delete_repeated_tasks(store) == (0, 2)


@_RULES
async def test_a_change_right_before_the_delete_keeps_the_task(more):
    class Raced(TaskStore):
        async def get_with_version(self, task_id):
            found = await super().get_with_version(task_id)
            self._mem[task_id].update(status="in_progress", updated_at=9e9)
            return found

    store = Raced()
    _stored(store, _task(**more), _task(**more))
    assert await delete_repeated_tasks(store) == (0, 2)


@_RULES
async def test_the_open_task_stays_when_the_better_copy_is_declined_meanwhile(more):
    first, second = _task(**more), _task(**more)
    better = first if more else second  # by source_id the oldest stays, by title the newest

    class Declined(TaskStore):
        async def list_all(self, **kwargs):
            tasks = await super().list_all(**kwargs)
            self._mem[better.task_id]["status"] = "wont_do"
            return tasks

    store = Declined()
    _stored(store, first, second)
    assert await delete_repeated_tasks(store) == (0, 2)


async def test_the_claim_is_given_back_after_the_clean_up():
    from tasks.run_lease import claim_task_run, release_task_run

    store = TaskStore()
    kept = _task(TaskStatus.IN_PROGRESS, title="a", source_id="o/r#1")
    _stored(store, kept, _task(title="b", source_id="o/r#1"))
    gone = next(i for i in store._mem if i != kept.task_id)
    assert await delete_repeated_tasks(store) == (1, 2)
    assert await claim_task_run(store, gone)
    await release_task_run(store, gone)


async def test_delete_if_checks_the_version(tmp_path, monkeypatch):
    from packages.storage import sqlite

    monkeypatch.setattr(sqlite, "_SQLITE_DB_PATH", str(tmp_path / "t.db"))
    for store in (TaskStore(), TaskStore(db=sqlite.SQLiteStore())):
        task = await store.create(_task())
        _, version = await store.get_with_version(task.task_id)
        assert not await store.delete_if(task.task_id, "older")
        assert await store.delete_if(task.task_id, version)
        assert await store.get(task.task_id) is None


@pytest.mark.parametrize("step", ["_heal_task_duplicates", "_heal_stuck_tasks", "_heal_blocked_backlog"])
async def test_self_heal_does_not_overwrite_what_the_worker_just_saved(step, monkeypatch):
    from services import self_heal

    class Raced(TaskStore):
        """The worker saves every task right after self-heal has read the list."""

        raced = False

        async def list_all(self, **kwargs):
            tasks = await super().list_all(**kwargs)
            for doc in () if self.raced else self._mem.values():
                doc.update(status="done", updated_at=9e9)
            self.raced = True
            return tasks

        async def get_with_version(self, task_id):
            found = await super().get_with_version(task_id)
            self._mem[task_id].update(updated_at=8e9)
            return found

    store = Raced()
    status = {"_heal_stuck_tasks": "in_progress", "_heal_blocked_backlog": "blocked"}.get(step, "todo")
    _stored(store, _task(TaskStatus(status), title="issue #7: x", source="ceo_direct",
                         started_at=1.0, updated_at=1.0))
    monkeypatch.setattr("tasks.store.get_task_store", lambda: store)
    monkeypatch.setattr("agent.agency._gh_repo", lambda: "o/r")
    await getattr(self_heal, step)()
    assert [doc["status"] for doc in store._mem.values()] == ["done"]


@_RULES
@pytest.mark.parametrize("copies", [2, 3, 5])
async def test_two_clean_ups_at_once_never_delete_every_copy(more, copies, tmp_path, monkeypatch):
    """By source_id the oldest stays, by title the newest: together they once deleted both."""
    import asyncio

    from packages.storage import sqlite

    monkeypatch.setattr(sqlite, "_SQLITE_DB_PATH", str(tmp_path / "t.db"))
    stores = [TaskStore(db=sqlite.SQLiteStore()) for _ in range(2)]
    for _ in range(10):
        for age in range(copies):
            doc = _task(created_at=1_000.0 + age, **more).model_dump(mode="json")
            await stores[0]._collection.insert_one({**doc, "_id": doc["task_id"]})
        await asyncio.gather(*(delete_repeated_tasks(store) for store in stores))
        assert await stores[0].list_all(limit=99)


async def test_a_waiting_copy_goes_although_an_agent_holds_the_running_one():
    from tasks.run_lease import claim_task_run, release_task_run

    store = TaskStore()
    running = _task(TaskStatus.IN_PROGRESS, title="a", source_id="o/r#1")
    _stored(store, running, _task(title="b", source_id="o/r#1"))
    assert await claim_task_run(store, running.task_id)
    try:
        assert await delete_repeated_tasks(store) == (1, 2)
        assert not await claim_task_run(store, running.task_id)  # the agent's claim is still there
    finally:
        await release_task_run(store, running.task_id)


async def test_a_better_copy_that_someone_has_just_claimed_keeps_both():
    from tasks.run_lease import claim_task_run, release_task_run

    store = TaskStore()
    older, newer = _task(), _task()
    _stored(store, older, newer)
    assert await claim_task_run(store, newer.task_id)
    try:
        assert await delete_repeated_tasks(store) == (0, 2)
    finally:
        await release_task_run(store, newer.task_id)


async def test_a_stop_between_the_two_claims_gives_the_first_one_back(monkeypatch):
    import asyncio

    from tasks import run_lease

    store, claimed, real = TaskStore(), [], run_lease.claim_task_run
    _stored(store, _task(), _task())

    async def _stops(store_, task_id):
        if claimed:
            raise asyncio.CancelledError
        claimed.append(task_id)
        return await real(store_, task_id)

    monkeypatch.setattr("tasks.startup_dedupe.claim_task_run", _stops)
    with pytest.raises(asyncio.CancelledError):
        await delete_repeated_tasks(store)
    assert await real(store, claimed[0])
    await run_lease.release_task_run(store, claimed[0])
