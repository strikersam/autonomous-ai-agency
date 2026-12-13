"""tests/test_hermes_server.py — the agency's OWN Hermes runtime server.

services/hermes_server.py speaks the API runtimes/adapters/hermes.py calls
(GET /health, POST /tasks) and executes via InternalAgentAdapter. These tests
pin that contract without any real LLM call (execute is monkeypatched).
"""
from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from services.hermes_server import app
from runtimes.base import TaskResult


client = TestClient(app)


@pytest.fixture(autouse=True)
def _hermes_key(monkeypatch):
    """/tasks fails closed without HERMES_API_KEY, so every test configures one."""
    monkeypatch.setenv("HERMES_API_KEY", "test-key")
    client.headers["Authorization"] = "Bearer test-key"
    yield
    client.headers.pop("Authorization", None)


def test_tasks_refused_when_no_key_is_configured(monkeypatch):
    """Regression: an unset HERMES_API_KEY must not leave /tasks open."""
    monkeypatch.delenv("HERMES_API_KEY", raising=False)
    r = client.post("/tasks", json={"instruction": "x"})
    assert r.status_code == 401


def test_health_reports_ours():
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["runtime"] == "hermes"
    assert body["ours"] is True            # our own Hermes, not NousResearch
    assert "version" in body


def test_tasks_executes_via_internal_agent():
    async def fake_execute(self, spec):
        # Echo back so we can assert the spec was built from the request body.
        return TaskResult(
            runtime_id="internal_agent",
            task_id=spec.task_id,
            success=True,
            output=f"done: {spec.instruction}",
            artifacts=[{"path": "x.py"}],
        )

    with patch("runtimes.adapters.internal_agent.InternalAgentAdapter.execute", fake_execute):
        r = client.post("/tasks", json={"instruction": "add a docstring", "task_type": "code_review"})

    assert r.status_code == 200
    body = r.json()
    assert body["success"] is True
    assert body["status"] == "done"
    assert "add a docstring" in body["output"]
    assert body["artifacts"] == [{"path": "x.py"}]
    assert body["task_id"]                  # a task_id was generated


def test_tasks_failure_is_reported_not_crashed():
    async def boom(self, spec):
        raise RuntimeError("brain unreachable")

    with patch("runtimes.adapters.internal_agent.InternalAgentAdapter.execute", boom):
        r = client.post("/tasks", json={"instruction": "do a thing"})

    assert r.status_code == 200            # never 500 — surfaced as a failed task
    body = r.json()
    assert body["success"] is False
    assert body["status"] == "failed"
    assert "brain unreachable" in body["output"]


def test_tasks_failure_log_line_carries_the_reason(caplog):
    """The alerts feed shows only the log message's first line; it must say why."""
    async def boom(self, spec):
        raise RuntimeError("brain unreachable")

    with caplog.at_level("ERROR"), patch(
        "runtimes.adapters.internal_agent.InternalAgentAdapter.execute", boom
    ):
        client.post("/tasks", json={"instruction": "do a thing", "task_id": "task_abc"})

    first_lines = [r.getMessage().splitlines()[0] for r in caplog.records]
    assert "hermes_server: task task_abc failed: RuntimeError: brain unreachable" in first_lines



def test_tasks_failure_log_line_survives_a_newline_in_the_task_id(caplog):
    async def boom(self, spec):
        raise RuntimeError("brain unreachable")

    with caplog.at_level("ERROR"), patch(
        "runtimes.adapters.internal_agent.InternalAgentAdapter.execute", boom
    ):
        client.post("/tasks", json={"instruction": "do a thing", "task_id": "a\nb"})

    first_lines = [r.getMessage().splitlines()[0] for r in caplog.records]
    assert "hermes_server: task a\\nb failed: RuntimeError: brain unreachable" in first_lines


def test_tasks_failure_log_keeps_unicode_ids_and_escapes_reason_newlines(caplog):
    # A printable id stays searchable (not caf\xe9); a reason that starts with a
    # line break still lands on the first line.
    async def boom(self, spec):
        raise RuntimeError("\nconnection refused")

    with caplog.at_level("ERROR"), patch(
        "runtimes.adapters.internal_agent.InternalAgentAdapter.execute", boom
    ):
        client.post("/tasks", json={"instruction": "do a thing", "task_id": "café"})

    first_lines = [r.getMessage().splitlines()[0] for r in caplog.records]
    assert "hermes_server: task café failed: RuntimeError: \\nconnection refused" in first_lines


def test_tasks_auth_gate_when_key_set(monkeypatch):
    monkeypatch.setenv("HERMES_API_KEY", "secret-key")
    # No/incorrect bearer → 401.
    r = client.post("/tasks", json={"instruction": "x"}, headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401


def test_tasks_sets_orchestrator_bypass_across_http_hop():
    """Regression: the Hermes runtime was 100% broken in orchestrator mode.

    The adapter reaches this server over an HTTP hop, so the ``_BYPASS``
    ContextVar the calling coordinator set does not propagate here. Without the
    server re-establishing it, ``AgentRunner.run()`` raises "blocked in
    orchestrator mode" and every Hermes task fails. This asserts the bypass is
    active *inside* ``execute()`` and is reset afterwards so it never leaks.
    """
    from services import workflow_orchestrator as _wo

    seen: dict[str, bool] = {}

    async def capture_execute(self, spec):
        seen["bypass_inside"] = _wo._BYPASS.get()
        return TaskResult(
            runtime_id="internal_agent",
            task_id=spec.task_id,
            success=True,
            output="ok",
            artifacts=[],
        )

    # Bypass must start False (no ambient context leaking in).
    assert _wo._BYPASS.get() is False
    with patch(
        "runtimes.adapters.internal_agent.InternalAgentAdapter.execute",
        capture_execute,
    ):
        r = client.post("/tasks", json={"instruction": "do work"})

    assert r.status_code == 200
    assert seen.get("bypass_inside") is True   # enabled for the sanctioned run
    assert _wo._BYPASS.get() is False          # and reset afterwards — no leak
