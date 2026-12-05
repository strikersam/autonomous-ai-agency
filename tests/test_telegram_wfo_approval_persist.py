"""Regression: the Telegram workflow Approve button must not leave "Approved" on screen when
the approval could not be saved (``ApprovalNotPersisted`` from ``approve_async``)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import telegram_bot as tb
from services.workflow_run_guards import ApprovalNotPersisted


@pytest.fixture
def captured(monkeypatch):
    """Make user 42 an allowed admin and capture the Telegram UI calls."""
    monkeypatch.setattr(tb, "ALLOWED_USER_IDS", {42})
    monkeypatch.setattr(tb, "ADMIN_USER_IDS", {42})
    log: dict = {"edits": [], "answers": []}

    async def fake_edit(token, chat_id, message_id, text, keyboard=None, parse_mode="Markdown"):
        await asyncio.sleep(0)  # a real edit yields to the loop mid-request
        log["edits"].append((text, keyboard))

    async def fake_answer(token, callback_id, text="", *, show_alert=False):
        await asyncio.sleep(0)
        log["answers"].append(text)

    monkeypatch.setattr(tb, "_edit_message", fake_edit)
    monkeypatch.setattr(tb, "_answer_callback", fake_answer)
    return log


class _Orchestrator:
    def __init__(self, approve_async_exc: Exception | None = None) -> None:
        self._exc = approve_async_exc

    def approve(self, run_id: str, approved_by: str = "human"):
        return SimpleNamespace(run_id=run_id, status="awaiting_approval", approved=True)

    async def approve_async(self, run_id: str, approved_by: str = "human"):
        if self._exc is not None:
            raise self._exc
        return SimpleNamespace(run_id=run_id, status="queued")


_CALLBACK = {
    "id": "cb1",
    "from": {"id": 42},
    "message": {"chat": {"id": 100}, "message_id": 7},
    "data": "wfo:approve:wfo_abc123",
}


async def _press_approve(monkeypatch, orchestrator: _Orchestrator) -> None:
    monkeypatch.setattr(
        "services.workflow_orchestrator.get_workflow_orchestrator", lambda: orchestrator
    )
    await tb._process_callback("tok", dict(_CALLBACK))
    await asyncio.gather(*list(tb._bg_tasks))


async def test_unsaved_approval_is_reported_not_left_as_approved(captured, monkeypatch):
    await _press_approve(monkeypatch, _Orchestrator(ApprovalNotPersisted("not saved")))

    final_text, final_keyboard = captured["edits"][-1]
    assert "could not be saved" in final_text
    assert "wfo_abc123" in final_text
    # The Approve/Reject buttons come back so the operator can retry.
    callbacks = [b["callback_data"] for row in final_keyboard for b in row]
    assert callbacks == ["wfo:approve:wfo_abc123", "wfo:reject:wfo_abc123"]


async def test_saved_approval_still_reads_approved(captured, monkeypatch):
    await _press_approve(monkeypatch, _Orchestrator())

    assert len(captured["edits"]) == 1
    text, keyboard = captured["edits"][0]
    assert "Approved" in text and "wfo_abc123" in text
    assert keyboard is None
