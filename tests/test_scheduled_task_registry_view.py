"""tests/test_scheduled_task_registry_view.py — /api/admin/scheduled-tasks (issue #2018 item 4)."""
from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from agent.loop_registry import load_registry_sync
from packages.runs.models import RunRecord, RunState
from packages.runs.store import RunStore, set_run_store
from tasks import store as task_store_mod
from tasks.models import Task, TaskStatus
from tasks.store import TaskStore

ADMIN = {"_id": "root", "email": "root@example.com", "role": "admin"}
ALICE = {"_id": "alice", "email": "alice@example.com", "role": "user"}
BASE = "/api/admin/scheduled-tasks"


@pytest.fixture
def env(monkeypatch):
    from backend.server import app, get_current_user

    runs, tasks = RunStore(), TaskStore()
    set_run_store(runs)
    monkeypatch.setattr(task_store_mod, "_global_store", tasks)
    holder = {"user": ADMIN}

    def _user():
        if holder["user"] is None:
            raise HTTPException(status_code=401, detail="Not authenticated")
        return holder["user"]

    app.dependency_overrides[get_current_user] = _user
    c = TestClient(app, raise_server_exceptions=False)
    c.holder, c.runs, c.tasks = holder, runs, tasks
    yield c
    app.dependency_overrides.clear()
    set_run_store(None)


def _seed(c, state: RunState, *, title: str | None = None, **kw) -> RunRecord:
    task_id = None
    if title is not None:
        task = Task(owner_id="alice", title=title, status=TaskStatus.IN_PROGRESS)
        asyncio.run(c.tasks.create(task))
        task_id = task.task_id
    run = RunRecord(owner_id="alice", state=state, task_id=task_id, **kw)
    asyncio.run(c.runs.create(run))
    return run


def test_unauthenticated_is_401(env):
    env.holder["user"] = None
    assert env.get(BASE).status_code == 401
    assert env.post(f"{BASE}/runs/x/stop", json={"confirm": True}).status_code == 401


def test_unauthenticated_without_override_is_401():
    from backend.server import app

    c = TestClient(app, raise_server_exceptions=False)
    assert c.get(BASE).status_code == 401
    assert c.post(f"{BASE}/runs/x/stop", json={"confirm": True}).status_code == 401


def test_non_admin_is_403(env):
    rid = _seed(env, RunState.QUEUED).run_id
    env.holder["user"] = ALICE
    assert env.get(BASE).status_code == 403
    assert env.post(f"{BASE}/runs/{rid}/stop", json={"confirm": True}).status_code == 403
    assert asyncio.run(env.runs.get(rid)).state == RunState.QUEUED


def test_list_returns_registry_loops_and_only_in_flight_runs(env):
    live = _seed(env, RunState.RUNNING, title="Write the report")
    queued = _seed(env, RunState.QUEUED)
    done = _seed(env, RunState.SUCCEEDED)
    r = env.get(BASE)
    assert r.status_code == 200
    body = r.json()
    expected_ids = [l.id for l in load_registry_sync().loops]
    assert expected_ids and [l["id"] for l in body["loops"]] == expected_ids
    assert body["loops_error"] is False
    ids = {row["run_id"]: row for row in body["in_flight"]}
    assert set(ids) == {live.run_id, queued.run_id} and done.run_id not in ids
    assert ids[live.run_id]["task_title"] == "Write the report"
    assert ids[live.run_id]["state"] == "running"


def test_only_a_deleted_task_is_reported_missing(env):
    gone, unnamed = _seed(env, RunState.RUNNING), _seed(env, RunState.RUNNING)
    asyncio.run(env.runs.update(gone.run_id, {"task_id": "task_deleted"}))
    asyncio.run(env.runs.update(unnamed.run_id, {"task_id": None}))
    # A workflow step's run is stored before its task is.
    step = _seed(env, RunState.QUEUED, parent_run_id=unnamed.run_id)
    asyncio.run(env.runs.update(step.run_id, {"task_id": "task_not_created_yet"}))
    rows = {r["run_id"]: r["task_missing"] for r in env.get(BASE).json()["in_flight"]}
    assert rows == {gone.run_id: True, unnamed.run_id: False, step.run_id: False}


def test_a_failed_tasks_kept_run_is_not_listed_as_waiting(env):
    waiting = _seed(env, RunState.RETRYING, title="open")
    kept = _seed(env, RunState.RETRYING, title="failed")
    task = asyncio.run(env.tasks.get(kept.task_id))
    task.status = TaskStatus.FAILED
    asyncio.run(env.tasks.update(task))
    assert [r["run_id"] for r in env.get(BASE).json()["in_flight"]] == [waiting.run_id]


def test_every_loop_has_a_plain_summary():
    assert [l.id for l in load_registry_sync().loops if not l.summary] == []


def test_list_degrades_when_registry_unreadable(env, monkeypatch):
    import backend.scheduled_tasks_router as mod

    async def _boom(*_a, **_k):
        raise OSError("gone")

    monkeypatch.setattr(mod, "load_registry", _boom)
    body = env.get(BASE).json()
    assert body["loops"] == [] and body["loops_error"] is True


@pytest.mark.parametrize("payload", [{}, {"confirm": False}])
def test_stop_without_confirm_is_rejected(env, payload):
    rid = _seed(env, RunState.QUEUED).run_id
    r = env.post(f"{BASE}/runs/{rid}/stop", json=payload)
    assert r.status_code == 400
    after = asyncio.run(env.runs.get(rid))
    assert after.state == RunState.QUEUED and after.cancel_requested is False


@pytest.mark.parametrize("value", ["true", 1, "yes", "1"])
def test_stop_rejects_a_confirm_that_is_not_the_boolean_true(env, value):
    """Only the JSON boolean ``true`` confirms; strings and numbers must not be coerced."""
    rid = _seed(env, RunState.QUEUED).run_id
    r = env.post(f"{BASE}/runs/{rid}/stop", json={"confirm": value})
    assert r.status_code == 422
    after = asyncio.run(env.runs.get(rid))
    assert after.state == RunState.QUEUED and after.cancel_requested is False


def test_stop_queued_run_settles_it_and_its_task(env):
    run = _seed(env, RunState.QUEUED, title="Queued work")
    r = env.post(f"{BASE}/runs/{run.run_id}/stop", json={"confirm": True})
    assert r.status_code == 200
    j = r.json()
    assert j["state"] == "cancelled" and j["settled"] is True and j["cancel_requested"] is True
    assert j["flagged"] == [run.run_id]
    assert asyncio.run(env.tasks.get(run.task_id)).status == TaskStatus.WONT_DO
    assert env.post(f"{BASE}/runs/{run.run_id}/stop", json={"confirm": True}).status_code == 409


def test_stop_running_run_flags_it_and_its_children(env):
    parent = _seed(env, RunState.RUNNING)
    child = _seed(env, RunState.QUEUED, parent_run_id=parent.run_id, root_run_id=parent.run_id)
    j = env.post(f"{BASE}/runs/{parent.run_id}/stop", json={"confirm": True}).json()
    assert j["state"] == "running" and j["cancel_requested"] is True and j["settled"] is False
    assert set(j["flagged"]) == {parent.run_id, child.run_id}
    assert asyncio.run(env.runs.get(parent.run_id)).cancel_requested is True
    assert asyncio.run(env.runs.get(child.run_id)).state == RunState.CANCELLED


def test_stop_unknown_run_is_404(env):
    assert env.post(f"{BASE}/runs/run_missing/stop", json={"confirm": True}).status_code == 404
