"""GET /api/tasks/counts — totals over the same set GET /api/tasks/ lists.

The list is paginated (50 by default), so the dashboard donut and board column
badges read their totals here. For admins the list spans every owner, so the
counts must too; they used to cover only the admin's own and system tasks.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import tasks.api as tasks_api
from tasks.api import task_router
from tasks.models import Task, TaskStatus
from tasks.store import TaskStore, set_task_store
from tests._runs_task_fixtures import sqlite_pair


@pytest.fixture()
def task_store(monkeypatch) -> TaskStore:
    store = TaskStore()
    set_task_store(store)
    monkeypatch.setattr(tasks_api, "_COUNTS_CACHE", {})
    return store


def _client(role: str, email: str) -> TestClient:
    app = FastAPI()

    @app.middleware("http")
    async def inject_user(request: Request, call_next):
        request.state.user = SimpleNamespace(email=email, role=role)
        return await call_next(request)

    app.include_router(task_router)
    return TestClient(app)


async def _seed(store: TaskStore) -> None:
    for i in range(60):  # more than one list page
        await store.create(Task(owner_id="other@x.com", title=f"o{i}", status=TaskStatus.DONE))
    await store.create(Task(owner_id="me@x.com", title="mine", status=TaskStatus.TODO))


@pytest.mark.asyncio
async def test_admin_counts_cover_every_owner_beyond_one_page(task_store):
    await _seed(task_store)
    counts = _client("admin", "admin@x.com").get("/api/tasks/counts").json()["counts"]
    assert counts == {"done": 60, "todo": 1}


@pytest.mark.asyncio
async def test_non_admin_counts_stay_scoped_to_own_tasks(task_store):
    await _seed(task_store)
    counts = _client("user", "me@x.com").get("/api/tasks/counts").json()["counts"]
    assert counts == {"todo": 1}


@pytest.mark.asyncio
async def test_gate_counts_are_uncapped_and_scoped(task_store):
    # /awaiting-approval lists at most 50; the counts must not stop there.
    for i in range(55):
        await task_store.create(Task(owner_id="system:trend-scoping", title=f"g{i}", requires_approval=True))
    await task_store.create(Task(owner_id="me@x.com", title="mine gated", requires_approval=True))
    await task_store.create(Task(owner_id="me@x.com", title="approved", requires_approval=True, execution_approved=True))

    admin = _client("admin", "admin@x.com").get("/api/tasks/counts").json()
    assert admin["awaiting_approval"] == {"todo": 56}
    user = _client("user", "me@x.com").get("/api/tasks/counts").json()
    assert user["awaiting_approval"] == {"todo": 1}


async def _seed_in_progress(store: TaskStore) -> None:
    def task(title: str, owner: str = "other@x.com", **fields) -> Task:
        return Task(owner_id=owner, title=title, status=TaskStatus.IN_PROGRESS, **fields)

    for item in (
        task("reworked", pending_agent_run=True),
        task("approved", pending_agent_run=True, requires_approval=True, execution_approved=True),
        task("mine", owner="me@x.com", pending_agent_run=True),
        task("shared", owner="system", pending_agent_run=True),
        task("running", pending_agent_run=False),
        task("busy, runs again after", pending_agent_run=True, rerun_requested=True),
        task("at the gate", requires_approval=True),
        task("shared, at the gate", owner="system", requires_approval=True),
        Task(owner_id="other@x.com", title="new", status=TaskStatus.TODO, pending_agent_run=True),
    ):
        await store.create(item)


@pytest.mark.asyncio
async def test_queued_counts_in_progress_tasks_no_agent_has_taken(task_store):
    await _seed_in_progress(task_store)
    admin = _client("admin", "admin@x.com").get("/api/tasks/counts").json()
    assert (admin["counts"]["in_progress"], admin["awaiting_approval"], admin["queued"]) == (8, {"in_progress": 2}, 4)
    user = _client("user", "me@x.com").get("/api/tasks/counts").json()
    assert (user["counts"]["in_progress"], user["awaiting_approval"], user["queued"]) == (3, {}, 3)  # own plus shared


@pytest.mark.asyncio
async def test_queued_is_the_same_from_the_database(tmp_path):
    async with sqlite_pair(tmp_path) as (store, _):
        await _seed_in_progress(store)
        assert store._mode == "mongo"
        assert (await store.count_queued(), await store.count_queued("me@x.com")) == (6, 3)  # with the gate


@pytest.mark.asyncio
@pytest.mark.parametrize("full, tags, decides", [(True, ["deploy"], "agency"), (False, [], "agency"),
                                                 (False, ["deploy"], "person"), (None, [], "person")])
async def test_finished_work_says_who_decides_about_it(task_store, monkeypatch, full, tags, decides):
    """*full* None: the review autopilot is switched off."""
    from tasks import review_autopilot

    monkeypatch.setattr(review_autopilot, "enabled", lambda: full is not None)
    monkeypatch.setattr(review_autopilot, "full_autonomy", lambda: bool(full))
    monkeypatch.setattr(tasks_api, "_LIST_ALL_CACHE", {})
    await task_store.create(Task(task_id="r", owner_id="me@x.com", title="r", status=TaskStatus.IN_REVIEW, tags=tags))
    await task_store.create(Task(task_id="t", owner_id="me@x.com", title="t", status=TaskStatus.TODO))
    client = _client("admin", "me@x.com")
    listed = {t["task_id"]: t for t in client.get("/api/tasks/").json()["tasks"]}
    assert listed["r"]["review_by"] == client.get("/api/tasks/r").json()["task"]["review_by"] == decides
    assert "review_by" not in listed["t"]
