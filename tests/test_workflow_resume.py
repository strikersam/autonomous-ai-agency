from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from backend.workflow_resume_router import build_workflow_resume_router
from services.workflow_resume import resume_refusal


# ── Refusal rules ─────────────────────────────────────────────────────────────


def _run(status: str, *, request: object = object(), verification: object = None):
    run = SimpleNamespace(status=status, verification=verification)
    run._request = request
    return run


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_failed_or_cancelled_run_is_resumable(status: str) -> None:
    assert resume_refusal(_run(status)) is None


@pytest.mark.parametrize("status", ["done", "running", "queued", "awaiting_approval", "pending"])
def test_other_statuses_are_refused(status: str) -> None:
    assert "failed or cancelled" in resume_refusal(_run(status))


def test_run_without_a_stored_request_is_refused() -> None:
    assert "no stored request" in resume_refusal(_run("failed", request=None))


def test_failed_verification_has_nothing_left_to_resume() -> None:
    failed = SimpleNamespace(passed=False)
    assert "nothing left" in resume_refusal(_run("failed", verification=failed))


# ── Orchestrator: finished phases are not re-run ──────────────────────────────


@pytest.fixture
def orch(monkeypatch):
    from services import orchestrator_queue
    from services.orchestrator_checkpoint import OrchestratorCheckpointStore, _NoopDB
    from services.workflow_orchestrator import get_workflow_orchestrator, reset_orchestrator

    reset_orchestrator()
    o = get_workflow_orchestrator()
    store = OrchestratorCheckpointStore()
    store._store = _NoopDB()
    monkeypatch.setattr(o, "_get_checkpoint_store", lambda: store)

    def no_queue():
        raise RuntimeError("no queue in this test")  # resume falls back to inline execution

    monkeypatch.setattr(orchestrator_queue, "get_orchestrator_queue", no_queue)
    calls: list[str] = []

    def recorder(phase):
        async def handler(run, req):
            calls.append(phase.value)
        return handler

    o._phase_handlers = {phase: recorder(phase) for phase in o._phase_handlers}
    o.calls = calls
    return o


def _failed_run(o, run_id: str, *, approved: bool, auto_approve: bool):
    from services.workflow_orchestrator import (
        ClassifyOutput, ExecutionRequest, PlanOutput, WorkflowRun,
    )

    run = WorkflowRun(run_id=run_id)
    run._request = ExecutionRequest(request="resume me", user_id="u1", auto_approve=auto_approve)
    run.user_id, run.status, run.approved = "u1", "failed", approved
    run.error = "RuntimeError: provider down"
    run.classify = ClassifyOutput(domain="dev", task_type="review")
    run.plan = PlanOutput(goal="resume me")
    o._runs[run_id] = run
    return run


async def test_resume_skips_finished_phases(orch) -> None:
    _failed_run(orch, "r1", approved=True, auto_approve=True)
    result = await orch.resume_failed("r1")
    assert "classify" not in orch.calls and "plan" not in orch.calls
    assert "execute" in orch.calls
    assert result.status == "done" and result.error is None


async def test_unapproved_plan_goes_back_to_the_gate(orch) -> None:
    _failed_run(orch, "r2", approved=False, auto_approve=False)
    result = await orch.resume_failed("r2")
    assert result.status == "awaiting_approval"
    assert orch.calls == []


async def test_unknown_and_unresumable_runs_raise(orch) -> None:
    with pytest.raises(KeyError):
        await orch.resume_failed("nope")
    run = _failed_run(orch, "r3", approved=True, auto_approve=True)
    run.status = "done"
    with pytest.raises(ValueError):
        await orch.resume_failed("r3")
    assert orch.calls == []


async def test_refused_queue_keeps_the_original_error(orch, monkeypatch) -> None:
    from services import orchestrator_queue

    class _Refusing:
        async def enqueue(self, *_a, **_kw):
            return False

    monkeypatch.setattr(orchestrator_queue, "get_orchestrator_queue", lambda: _Refusing())
    _failed_run(orch, "r5", approved=True, auto_approve=True)
    result = await orch.resume_failed("r5")
    assert result.status == "failed" and result.error == "RuntimeError: provider down"


async def test_kill_switch_still_applies(orch, monkeypatch) -> None:
    from packages.config import autonomy_limits

    monkeypatch.setattr(autonomy_limits, "kill_switch_engaged", lambda: True)
    _failed_run(orch, "r4", approved=True, auto_approve=True)
    result = await orch.resume_failed("r4")
    assert result.status == "failed" and orch.calls == []


# ── Endpoint ──────────────────────────────────────────────────────────────────


class _FakeOrch:
    def __init__(self, outcome):
        self.outcome = outcome
        self.run = SimpleNamespace(user_id="owner")

    def get_run(self, run_id):
        return self.run if run_id == "r1" else None

    async def resume_failed(self, run_id):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return SimpleNamespace(status=self.outcome, as_dict=lambda: {"run_id": run_id})


def _app(outcome) -> TestClient:
    async def require_user(request: Request) -> dict:
        who = request.headers.get("x-user")
        if not who:
            raise HTTPException(status_code=401, detail="no")
        return {"id": who}

    def owned(orchestrator, run_id, user):
        run = orchestrator.get_run(run_id)
        if run is None or run.user_id != user["id"]:
            raise HTTPException(status_code=404, detail="Run not found")
        return run

    app = FastAPI()
    fake = _FakeOrch(outcome)
    app.include_router(build_workflow_resume_router(require_user, owned, lambda: fake))
    return TestClient(app)


URL = "/api/workflow/orchestrator/runs/r1/resume"


def test_resume_needs_auth() -> None:
    assert _app("queued").post(URL).status_code == 401


def test_another_users_run_reads_as_missing() -> None:
    assert _app("queued").post(URL, headers={"x-user": "intruder"}).status_code == 404


def test_queued_resume_answers_202() -> None:
    resp = _app("queued").post(URL, headers={"x-user": "owner"})
    assert resp.status_code == 202 and resp.json()["status"] == "queued"


def test_unresumable_run_is_409_with_a_generic_detail() -> None:
    resp = _app(ValueError("status: done")).post(URL, headers={"x-user": "owner"})
    assert resp.status_code == 409 and "done" not in resp.json()["detail"]


def test_unexpected_error_is_a_generic_500() -> None:
    resp = _app(RuntimeError("secret internals")).post(URL, headers={"x-user": "owner"})
    assert resp.status_code == 500 and "secret" not in resp.text


def test_route_is_mounted_on_the_real_app(client) -> None:
    assert client.post(URL).status_code in (401, 403)
