"""GET /api/tasks/awaiting-approval — dashboard surface for the pre-execution gate.

The Telegram gate notification told operators to approve "via the dashboard",
but no dashboard endpoint listed parked tasks: system-owned gated tasks (e.g.
trend scoping's ``system:trend-scoping``) were invisible on the paginated
board. This endpoint returns every task parked at the gate for admins, and
only the caller's own for non-admins.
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


@pytest.fixture()
def task_store() -> TaskStore:
    store = TaskStore()
    set_task_store(store)
    return store


def _client(role: str, email: str) -> TestClient:
    app = FastAPI()

    @app.middleware("http")
    async def inject_user(request: Request, call_next):
        request.state.user = SimpleNamespace(email=email, role=role)
        return await call_next(request)

    app.include_router(task_router)
    return TestClient(app)


async def _seed(store: TaskStore) -> Task:
    parked = Task(
        owner_id="system:trend-scoping",
        title="trend Digital Pantheon",
        requires_approval=True,
        pending_agent_run=False,  # parked by the dispatcher's gate
    )
    await store.create(parked)
    # Already approved — must not appear.
    await store.create(Task(
        owner_id="system:trend-scoping", title="approved trend",
        requires_approval=True, execution_approved=True,
    ))
    # Rejected → BLOCKED — must not appear.
    await store.create(Task(
        owner_id="system:trend-scoping", title="rejected trend",
        requires_approval=True, status=TaskStatus.BLOCKED,
        blocked_reason="Execution rejected",
    ))
    # Ordinary task — must not appear.
    await store.create(Task(owner_id="o@x.com", title="routine"))
    return parked


@pytest.mark.asyncio
async def test_admin_sees_system_owned_gated_tasks(task_store):
    parked = await _seed(task_store)

    resp = _client("admin", "admin@example.com").get("/api/tasks/awaiting-approval")

    assert resp.status_code == 200
    tasks = resp.json()["tasks"]
    assert [t["task_id"] for t in tasks] == [parked.task_id]
    assert all("execution_log" not in t for t in tasks)


@pytest.mark.asyncio
async def test_non_admin_sees_only_own_gated_tasks(task_store):
    await _seed(task_store)
    mine = Task(owner_id="o@x.com", title="my gated deploy", requires_approval=True)
    await task_store.create(mine)

    resp = _client("user", "o@x.com").get("/api/tasks/awaiting-approval")

    assert resp.status_code == 200
    assert [t["task_id"] for t in resp.json()["tasks"]] == [mine.task_id]


@pytest.mark.asyncio
async def test_approving_removes_task_from_awaiting_list(task_store, monkeypatch):
    parked = await _seed(task_store)
    # Don't spin up the real execution coordinator from the background task.
    monkeypatch.setattr(tasks_api, "_queue_task_execution", lambda *a, **k: None)
    client = _client("admin", "admin@example.com")

    resp = client.post(f"/api/tasks/{parked.task_id}/approve-execution", json={"approve": True})

    assert resp.status_code == 200
    assert resp.json()["task"]["execution_approved"] is True
    assert client.get("/api/tasks/awaiting-approval").json()["tasks"] == []


@pytest.mark.asyncio
async def test_rejecting_removes_task_from_awaiting_list(task_store):
    parked = await _seed(task_store)
    client = _client("admin", "admin@example.com")

    resp = client.post(
        f"/api/tasks/{parked.task_id}/approve-execution",
        json={"approve": False, "reason": "not now"},
    )

    assert resp.status_code == 200
    assert resp.json()["task"]["status"] == "wont_do"  # human decline, not a failure
    assert client.get("/api/tasks/awaiting-approval").json()["tasks"] == []


@pytest.mark.asyncio
async def test_retry_blocked_requeues_all_blocked(task_store, monkeypatch):
    monkeypatch.setattr(tasks_api, "_queue_task_execution", lambda *a, **k: None)
    for i in range(3):
        await task_store.create(Task(
            owner_id="o@x.com", title=f"blocked {i}", status=TaskStatus.BLOCKED,
            blocked_reason="No runtime available", pending_agent_run=False,
        ))
    # A non-blocked task must be left alone.
    await task_store.create(Task(owner_id="o@x.com", title="done", status=TaskStatus.DONE))

    resp = _client("user", "o@x.com").post("/api/tasks/retry-blocked")

    assert resp.status_code == 200
    assert resp.json()["retried"] == 3
    remaining_blocked = [t for t in await task_store.list_for_user("o@x.com")
                         if t.status is TaskStatus.BLOCKED]
    assert remaining_blocked == []


@pytest.mark.asyncio
async def test_comment_reengages_task_for_the_agent(task_store, monkeypatch):
    # A top-level comment on ANY status re-opens + re-queues the task so the
    # agent reads and acts on it — including on a terminal task.
    queued: list[str] = []
    monkeypatch.setattr(tasks_api, "_queue_task_execution",
                        lambda bg, req, tid: queued.append(tid))
    done = Task(owner_id="o@x.com", title="finished thing", status=TaskStatus.DONE)
    await task_store.create(done)
    client = _client("user", "o@x.com")

    resp = client.post(f"/api/tasks/{done.task_id}/comments", json={"body": "actually, also handle X"})

    assert resp.status_code == 201
    body = resp.json()
    assert body["queued"] is True
    assert body["task"]["status"] in ("in_progress", "todo")
    assert body["task"]["pending_agent_run"] is True
    assert queued == [done.task_id]


@pytest.mark.asyncio
async def test_threaded_reply_does_not_reengage(task_store, monkeypatch):
    queued: list[str] = []
    monkeypatch.setattr(tasks_api, "_queue_task_execution",
                        lambda bg, req, tid: queued.append(tid))
    done = Task(owner_id="o@x.com", title="finished", status=TaskStatus.DONE)
    from tasks.models import TaskComment
    parent = TaskComment(author="o@x.com", body="root")
    done.comments.append(parent)
    await task_store.create(done)
    client = _client("user", "o@x.com")

    resp = client.post(f"/api/tasks/{done.task_id}/comments",
                       json={"body": "just discussing", "reply_to": parent.comment_id})

    assert resp.status_code == 201
    assert resp.json()["queued"] is False
    assert queued == []                       # a reply is discussion, no re-run
    assert (await task_store.get(done.task_id)).status is TaskStatus.DONE


@pytest.mark.asyncio
async def test_retry_failed_requeues_only_failed(task_store, monkeypatch):
    monkeypatch.setattr(tasks_api, "_queue_task_execution", lambda *a, **k: None)
    failed = []
    for i in range(2):
        t = Task(owner_id="o@x.com", title=f"failed {i}", status=TaskStatus.FAILED)
        await task_store.create(t)
        failed.append(t.task_id)
    blocked = Task(owner_id="o@x.com", title="blocked", status=TaskStatus.BLOCKED)
    done = Task(owner_id="o@x.com", title="done", status=TaskStatus.DONE)
    await task_store.create(blocked)
    await task_store.create(done)

    resp = _client("user", "o@x.com").post("/api/tasks/retry-failed")

    assert resp.status_code == 200
    assert resp.json() == {"retried": 2, "scanned": 2}
    for tid in failed:
        t = await task_store.get(tid)
        assert t.status is TaskStatus.TODO and t.pending_agent_run is True
    assert (await task_store.get(blocked.task_id)).status is TaskStatus.BLOCKED
    assert (await task_store.get(done.task_id)).status is TaskStatus.DONE


@pytest.mark.asyncio
async def test_retry_failed_does_not_touch_other_users_tasks(task_store, monkeypatch):
    monkeypatch.setattr(tasks_api, "_queue_task_execution", lambda *a, **k: None)
    other = Task(owner_id="someone@else.com", title="theirs", status=TaskStatus.FAILED)
    await task_store.create(other)

    resp = _client("user", "o@x.com").post("/api/tasks/retry-failed")

    assert resp.json()["retried"] == 0
    assert (await task_store.get(other.task_id)).status is TaskStatus.FAILED


@pytest.mark.asyncio
async def test_retry_failed_flags_truncation_at_the_batch_limit(task_store, monkeypatch):
    monkeypatch.setattr(tasks_api, "_queue_task_execution", lambda *a, **k: None)
    monkeypatch.setattr(tasks_api, "_BULK_RETRY_LIMIT", 2)
    for i in range(3):
        await task_store.create(Task(owner_id="o@x.com", title=f"f{i}", status=TaskStatus.FAILED))

    first = _client("user", "o@x.com").post("/api/tasks/retry-failed").json()
    assert first["retried"] == 2 and first["truncated"] is True

    second = _client("user", "o@x.com").post("/api/tasks/retry-failed").json()
    assert second == {"retried": 1, "scanned": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("title,on,killed,who", [
    ("Rotate the API keys", "true", False, "agency"), ("Rotate the API keys", "false", False, "person"),
    ("Buy more credits", "true", False, "person"), ("Rotate the API keys", "true", True, "person")])
async def test_says_who_decides_about_a_parked_task(task_store, monkeypatch, title, on, killed, who):
    from packages.config import autonomy_limits, settings

    monkeypatch.setattr(settings, "agency_full_autonomy_raw", on)
    monkeypatch.setattr(autonomy_limits, "kill_switch_engaged", lambda: killed)
    parked = await task_store.create(Task(owner_id="o@x.com", title=title, requires_approval=True))
    done = await task_store.create(Task(owner_id="o@x.com", title="routine"))
    client = _client("admin", "admin@example.com")
    assert [t["approval_by"] for t in client.get("/api/tasks/awaiting-approval").json()["tasks"]] == [who]
    assert client.get(f"/api/tasks/{parked.task_id}").json()["task"]["approval_by"] == who
    assert "approval_by" not in client.get(f"/api/tasks/{done.task_id}").json()["task"]
