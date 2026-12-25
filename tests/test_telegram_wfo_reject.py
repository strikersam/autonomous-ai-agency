"""Regression: the Telegram workflow Reject button must close the run it rejects.

The handler called ``WorkflowOrchestrator.cancel_run``, which does not exist, so every Reject
raised ``AttributeError`` and left the run waiting for approval. The older test missed it
because its fake orchestrator had the method; these tests use the real one.
"""

from __future__ import annotations

import asyncio

import pytest

import telegram_bot as tb
from packages.runs.models import RunState
from packages.runs.orchestrator_binding import STATUS_TO_STATE
from packages.runs.task_binding import path_to
from services import workflow_orchestrator as wo

RUN_ID = "wfo_abc123"


class _Store:
    """A checkpoint store that records what was written, or refuses the write."""

    def __init__(self, exc: Exception | None = None) -> None:
        self.exc = exc
        self.statuses: list[str] = []
        self.during_save = lambda: None

    async def save_strict(self, run) -> None:
        self.during_save()
        if self.exc is not None:
            raise self.exc
        self.statuses.append(run.status)

    async def save(self, run) -> None:
        self.statuses.append(run.status)


@pytest.fixture
def captured(monkeypatch):
    """Make user 42 an allowed admin and capture the Telegram UI calls."""
    monkeypatch.setattr(tb, "ALLOWED_USER_IDS", {42})
    monkeypatch.setattr(tb, "ADMIN_USER_IDS", {42})
    log: dict = {"edits": [], "answers": []}

    async def fake_edit(token, chat_id, message_id, text, keyboard=None, parse_mode="Markdown"):
        log["edits"].append((text, keyboard))

    async def fake_answer(token, callback_id, text="", *, show_alert=False):
        log["answers"].append(text)

    monkeypatch.setattr(tb, "_edit_message", fake_edit)
    monkeypatch.setattr(tb, "_answer_callback", fake_answer)
    return log


@pytest.fixture
def orchestrator():
    wo.reset_orchestrator()
    orch = wo.get_workflow_orchestrator()
    orch._checkpoint_store = _Store()
    run = wo.WorkflowRun(run_id=RUN_ID)
    run.status = "awaiting_approval"
    orch._runs[RUN_ID] = run
    yield orch
    wo.reset_orchestrator()


async def _tap_reject(run_id: str = RUN_ID) -> None:
    await tb._process_callback("tok", {
        "id": "cb1",
        "from": {"id": 42},
        "message": {"chat": {"id": 100}, "message_id": 7},
        "data": f"wfo:reject:{run_id}",
    })


async def test_reject_closes_the_run_and_saves_it(captured, orchestrator):
    await _tap_reject()

    run = orchestrator._runs[RUN_ID]
    assert run.status == "cancelled"
    assert run.approved is False
    assert "telegram:42" in run.error
    assert orchestrator._checkpoint_store.statuses[0] == "cancelled"
    assert captured["answers"] == ["Rejected."]
    text, keyboard = captured["edits"][-1]
    assert "Rejected by telegram:42" in text and RUN_ID in text
    assert keyboard is None


async def test_rejected_run_can_no_longer_be_approved(captured, orchestrator):
    await _tap_reject()

    with pytest.raises(ValueError):
        orchestrator.approve(RUN_ID)


async def test_reject_unknown_run_says_not_found(captured, orchestrator):
    await _tap_reject("wfo_missing")

    assert "not found" in captured["answers"][-1].lower()
    assert "not found" in captured["edits"][-1][0].lower()


async def test_reject_after_approval_changes_nothing(captured, orchestrator):
    orchestrator.approve(RUN_ID, approved_by="dashboard")

    await _tap_reject()

    run = orchestrator._runs[RUN_ID]
    assert run.status == "awaiting_approval" and run.approved is True
    assert captured["answers"] == ["Already resolved."]
    assert "already approved" in captured["edits"][-1][0]


@pytest.mark.parametrize("status", ["running", "done", "cancelled"])
async def test_reject_outside_the_gate_changes_nothing(captured, orchestrator, status):
    orchestrator._runs[RUN_ID].status = status

    await _tap_reject()

    assert orchestrator._runs[RUN_ID].status == status
    assert captured["answers"] == ["Already resolved."]


async def test_unsaved_rejection_is_reported_and_can_be_retried(captured, orchestrator):
    orchestrator._checkpoint_store = _Store(RuntimeError("db down"))

    await _tap_reject()

    run = orchestrator._runs[RUN_ID]
    assert run.status == "awaiting_approval" and run.error is None
    text, keyboard = captured["edits"][-1]
    assert "could not be saved" in text
    assert [b["callback_data"] for row in keyboard for b in row] == [
        f"wfo:approve:{RUN_ID}", f"wfo:reject:{RUN_ID}"]


async def test_approval_during_the_save_is_refused(orchestrator):
    refused: list[ValueError] = []

    def approve_now() -> None:
        try:
            orchestrator.approve(RUN_ID)
        except ValueError as exc:
            refused.append(exc)

    orchestrator._checkpoint_store.during_save = approve_now
    run = await orchestrator.reject(RUN_ID, rejected_by="telegram:42")

    assert refused and run.status == "cancelled" and run.approved is False


async def test_failed_save_does_not_undo_a_later_state(orchestrator):
    from services.workflow_run_guards import RejectionNotPersisted

    store = _Store(RuntimeError("db down"))
    run = orchestrator._runs[RUN_ID]
    store.during_save = lambda: setattr(run, "status", "queued")  # resumed meanwhile
    orchestrator._checkpoint_store = store

    with pytest.raises(RejectionNotPersisted):
        await orchestrator.reject(RUN_ID)

    assert run.status == "queued"


async def test_late_correction_of_an_approval_does_not_hide_the_rejection(
        captured, orchestrator, monkeypatch):
    from services.workflow_run_guards import ApprovalNotPersisted

    editing, finish = asyncio.Event(), asyncio.Event()

    async def slow_correction(token, chat_id, message_id, text, keyboard=None, parse_mode="Markdown"):
        if "could not be saved" in text:
            editing.set()
            await finish.wait()
        captured["edits"].append((text, keyboard))

    async def unsaved(run_id, approved_by="human"):
        run = orchestrator._runs[run_id]
        run.approved, run.approved_by, run.approved_at = False, None, None
        raise ApprovalNotPersisted("not saved")

    monkeypatch.setattr(tb, "_edit_message", slow_correction)
    monkeypatch.setattr(orchestrator, "approve_async", unsaved)
    await tb._process_callback("tok", {
        "id": "cb0", "from": {"id": 42}, "data": f"wfo:approve:{RUN_ID}",
        "message": {"chat": {"id": 100}, "message_id": 7}})
    await asyncio.wait_for(editing.wait(), 5)
    reject = asyncio.create_task(_tap_reject())
    for _ in range(10):
        await asyncio.sleep(0)
    finish.set()
    await reject
    await asyncio.gather(*list(tb._bg_tasks))

    assert "Rejected" in captured["edits"][-1][0]
    assert tb._wfo_messages == {}


async def test_refused_resume_keeps_who_rejected_the_run(orchestrator, monkeypatch):
    run = await orchestrator.reject(RUN_ID, rejected_by="telegram:42")
    run._request = wo.ExecutionRequest(request="x")

    async def refused(run):
        return run

    monkeypatch.setattr(orchestrator, "_enqueue_resume", refused)
    result = await orchestrator.resume_failed(RUN_ID)

    assert result.error == "Rejected by telegram:42"


def test_run_ledger_follows_a_rejected_run():
    assert STATUS_TO_STATE["cancelled"] is RunState.CANCELLED
    assert path_to("waiting_for_approval", "cancelled")
