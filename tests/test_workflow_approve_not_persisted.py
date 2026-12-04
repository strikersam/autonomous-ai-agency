"""An approval that could not be saved answers 503, not an unhandled 500 (issue 2036)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import backend.server as server
from backend.server import app as backend_app
from services.workflow_run_guards import ApprovalNotPersisted


class _FailingOrchestrator:
    async def approve_async(self, run_id: str, approved_by: str = "human"):
        raise ApprovalNotPersisted(f"approval of run {run_id} could not be saved: mongo down")


@pytest.fixture
def client(monkeypatch):
    user = {"_id": "alice", "email": "alice@example.com", "role": "user"}
    backend_app.dependency_overrides[server.get_current_user] = lambda: user
    monkeypatch.setattr(server, "get_workflow_orchestrator", lambda: _FailingOrchestrator())
    monkeypatch.setattr(server, "_wfo_owned_run_or_404", lambda orch, run_id, user: None)
    yield TestClient(backend_app, raise_server_exceptions=False)
    backend_app.dependency_overrides.pop(server.get_current_user, None)


def test_unsaved_approval_returns_503_with_a_generic_message(client):
    resp = client.post("/api/workflow/orchestrator/approve/run-1")

    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert "mongo" not in detail.lower()
    assert "run-1" not in detail
