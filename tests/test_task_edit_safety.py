"""Edits from the task screens must not break the task lists, get lost, or be ignored."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import tasks.api as tasks_api
from tasks.models import Task, TaskStatus
from tasks.store import TaskStore, _validate_all, set_task_store


@pytest.fixture()
def store() -> TaskStore:
    store = TaskStore()
    set_task_store(store)
    return store


@pytest.fixture()
def client(store: TaskStore, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(tasks_api, "_queue_task_execution", lambda *_a, **_k: None)
    app = FastAPI()

    @app.middleware("http")
    async def inject_user(request: Request, call_next):
        request.state.user = SimpleNamespace(email="boss@example.com", role="admin")
        return await call_next(request)

    app.include_router(tasks_api.task_router)
    return TestClient(app)


def _add(store: TaskStore, **fields) -> Task:
    task = Task(owner_id="system", title="Keep me", **fields)
    asyncio.run(store.create(task))
    return task


def test_a_title_cannot_be_emptied(client, store):
    task = _add(store)
    assert client.patch(f"/api/tasks/{task.task_id}", json={"title": ""}).status_code == 422
    assert client.get(f"/api/tasks/{task.task_id}").json()["task"]["title"] == "Keep me"


def test_one_unreadable_record_does_not_empty_the_list(caplog):
    good = Task(owner_id="system", title="Good").model_dump()
    bad = {**good, "task_id": "task_bad", "title": ""}
    assert [t.title for t in _validate_all([bad, good])] == ["Good"]
    assert "task_bad" in caplog.text


def test_sprint_and_points_can_be_cleared_and_are_left_alone_otherwise(client, store):
    url = f"/api/tasks/{_add(store, sprint_id='s1', story_points=5).task_id}"
    kept = client.patch(url, json={"priority": "high", "title": None}).json()["task"]
    assert (kept["sprint_id"], kept["story_points"], kept["title"]) == ("s1", 5, "Keep me")
    cleared = client.patch(url, json={"sprint_id": None, "story_points": None}).json()["task"]
    assert (cleared["sprint_id"], cleared["story_points"]) == (None, None)


def test_guidance_given_with_an_approval_reaches_the_task(client, store):
    task = _add(store, requires_approval=True)
    body = {"approve": True, "reason": "Approved via dashboard", "guidance": " only staging "}
    after = client.post(f"/api/tasks/{task.task_id}/approve-execution", json=body).json()["task"]
    assert after["execution_approved"] is True and after["pending_agent_run"] is True
    assert [c["body"] for c in after["comments"]] == ["only staging"]


def test_an_approval_without_guidance_adds_no_comment(client, store):
    task = _add(store, requires_approval=True)
    after = client.post(f"/api/tasks/{task.task_id}/approve-execution", json={"approve": True, "reason": "ok"})
    assert after.json()["task"]["comments"] == []


def test_escalating_a_closed_task_is_refused_not_a_crash(client, store):
    task = _add(store, status=TaskStatus.WONT_DO)
    assert client.post(f"/api/tasks/{task.task_id}/escalate").status_code == 400


def test_a_blank_title_or_too_many_tags_is_refused(client, store):
    url = f"/api/tasks/{_add(store).task_id}"
    many = [f"t{i}" for i in range(21)]
    for body in ({"title": "  "}, {"tags": many}):
        assert client.patch(url, json=body).status_code == 422
        assert client.post("/api/tasks/", json={"title": "New", **body}).status_code == 422
    assert client.patch(url, json={"tags": many[:20], "title": " Renamed "}).status_code == 200
    assert client.get(url).json()["task"]["title"] == "Renamed"


def _break(store: TaskStore, task: Task) -> None:
    store._mem[task.task_id]["title"] = ""


def test_unreadable_records_at_the_front_do_not_hold_up_dispatch(store):
    for _ in range(3):
        _break(store, _add(store, priority="urgent", pending_agent_run=True))
    good = _add(store, pending_agent_run=True)
    for limit in (1, 2):
        assert [t.task_id for t in asyncio.run(store.list_pending(limit=limit))] == [good.task_id]


def test_an_unreadable_record_does_not_stop_the_recovery_of_stranded_tasks(store):
    bad = _add(store, status=TaskStatus.IN_PROGRESS, pending_agent_run=False)
    good = _add(store, status=TaskStatus.IN_PROGRESS, pending_agent_run=False)
    _break(store, bad)
    for task in (bad, good):
        store._mem[task.task_id]["updated_at"] = 1.0
    assert asyncio.run(store.reconcile_stranded_tasks()) == 1
    assert asyncio.run(store.get(good.task_id)).pending_agent_run is True
