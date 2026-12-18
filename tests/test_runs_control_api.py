"""tests/test_runs_control_api.py — worker control and step approval endpoints.

Every route is authenticated; fleet control and decisions are admin only; listing a
run's approvals is tenant checked; a decision is refused for an approval of another
run (404) or one that is no longer pending (409); only the three fixed command words
are accepted.
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from packages.runs import composition_approvals
from packages.runs.models import RunRecord, RunState
from packages.runs.store import RunStore, set_run_store

ALICE = {"_id": "alice", "email": "alice@example.com", "role": "user"}
BOB = {"_id": "bob", "email": "bob@example.com", "role": "user"}
ADMIN = {"_id": "root", "email": "root@example.com", "role": "admin"}


@pytest.fixture
def env():
    from backend.server import app, get_current_user

    runs = RunStore()
    set_run_store(runs)
    holder = {"user": ADMIN}

    def _user():
        if holder["user"] is None:
            raise HTTPException(status_code=401, detail="Not authenticated")
        return holder["user"]

    app.dependency_overrides[get_current_user] = _user
    c = TestClient(app, raise_server_exceptions=False)
    c.holder, c.runs = holder, runs
    yield c
    app.dependency_overrides.clear()
    set_run_store(None)


def _parked(c) -> tuple[str, str]:
    run = RunRecord(owner_id="alice", state=RunState.WAITING_FOR_APPROVAL,
                    waiting_reason="approval:approve")

    async def go():
        await c.runs.create(run)
        return await composition_approvals.ensure_requested(c.runs, run.run_id, "approve")

    return run.run_id, asyncio.run(go())


def test_every_control_route_needs_a_login(env):
    env.holder["user"] = None
    assert env.get("/api/runs/workers").status_code == 401
    assert env.post("/api/runs/workers/command", json={"command": "pause"}).status_code == 401
    assert env.get("/api/runs/r1/approvals").status_code == 401
    assert env.post("/api/runs/r1/approvals/a1", json={"approve": True}).status_code == 401


def test_fleet_control_is_admin_only(env):
    env.holder["user"] = ALICE
    assert env.get("/api/runs/workers").status_code == 403
    assert env.post("/api/runs/workers/command", json={"command": "pause"}).status_code == 403


def test_admin_pauses_and_resumes_the_fleet(env):
    assert env.post("/api/runs/workers/command", json={"command": "pause"}).json()["ok"]
    assert env.get("/api/runs/workers").json()["paused"] is True
    env.post("/api/runs/workers/command", json={"command": "resume"})
    assert env.get("/api/runs/workers").json()["paused"] is False


def test_only_fixed_command_words_are_accepted(env):
    r = env.post("/api/runs/workers/command", json={"command": "rm -rf /"})
    assert r.status_code == 422
    r = env.post("/api/runs/workers/command", json={"command": "pause", "worker_id": "ghost"})
    assert r.status_code == 404


def test_approvals_are_tenant_checked_and_decisions_admin_only(env):
    run_id, approval_id = _parked(env)
    env.holder["user"] = BOB
    assert env.get(f"/api/runs/{run_id}/approvals").status_code == 404
    env.holder["user"] = ALICE
    listed = env.get(f"/api/runs/{run_id}/approvals").json()["approvals"]
    assert [a["approval_id"] for a in listed] == [approval_id]
    r = env.post(f"/api/runs/{run_id}/approvals/{approval_id}", json={"approve": True})
    assert r.status_code == 403


def test_admin_decision_is_recorded_once(env):
    run_id, approval_id = _parked(env)
    r = env.post(f"/api/runs/{run_id}/approvals/{approval_id}", json={"approve": True,
                                                                      "note": "looks right"})
    assert r.status_code == 200 and r.json()["state"] == "approved"
    assert r.json()["resolver"] == "user:root"
    again = env.post(f"/api/runs/{run_id}/approvals/{approval_id}", json={"approve": False})
    assert again.status_code == 409
    kinds = [e.kind for e in asyncio.run(env.runs.list_events(run_id))]
    assert "approval_granted" in kinds


def test_an_approval_of_another_run_is_not_found(env):
    run_a, approval_a = _parked(env)
    run_b, _ = _parked(env)
    r = env.post(f"/api/runs/{run_b}/approvals/{approval_a}", json={"approve": True})
    assert r.status_code == 404


def _parked_on_op(c) -> tuple[str, str]:
    from packages.runs.operations import OperationLedger

    run = RunRecord(owner_id="alice", state=RunState.WAITING_FOR_APPROVAL,
                    waiting_reason="uncertain_side_effect", lease_token=1)

    async def go():
        await c.runs.create(run)
        op = await OperationLedger(c.runs).begin(run.run_id, "send_email", {"to": "x"}, {}, 1,
                                                 60, lease_remaining_s=120)
        return op.op_id

    return run.run_id, asyncio.run(go())


def test_resolving_an_operation_needs_an_admin(env):
    run_id, op_id = _parked_on_op(env)
    url = f"/api/runs/{run_id}/operations/{op_id}/resolve"
    env.holder["user"] = None
    assert env.post(url, json={"happened": True}).status_code == 401
    env.holder["user"] = ALICE
    assert env.post(url, json={"happened": True}).status_code == 403


def test_admin_resolves_an_operation_as_happened(env):
    run_id, op_id = _parked_on_op(env)
    url = f"/api/runs/{run_id}/operations/{op_id}/resolve"
    r = env.post(url, json={"happened": True, "note": "checked the mailbox"})
    assert r.status_code == 200 and r.json()["state"] == "committed"
    assert env.post(url, json={"happened": True}).status_code == 409  # already settled
    assert env.post(f"/api/runs/{run_id}/operations/nope/resolve",
                    json={"happened": True}).status_code == 404


def test_not_happened_without_a_reconciler_report_is_refused(env):
    run_id, op_id = _parked_on_op(env)
    r = env.post(f"/api/runs/{run_id}/operations/{op_id}/resolve", json={"happened": False})
    assert r.status_code == 409 and "reconciler" in r.json()["detail"]
