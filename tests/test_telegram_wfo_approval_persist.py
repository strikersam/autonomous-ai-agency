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


class _FirstAttemptFailsLate(_Orchestrator):
    """The first approve_async fails, but only after a second tap has been handled."""

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()
        self.calls = 0

    async def approve_async(self, run_id: str, approved_by: str = "human"):
        self.calls += 1
        if self.calls == 1:
            await self.release.wait()
            raise ApprovalNotPersisted("not saved")
        return SimpleNamespace(run_id=run_id, status="queued")


async def test_stale_failure_does_not_overwrite_a_later_successful_tap(captured, monkeypatch):
    orchestrator = _FirstAttemptFailsLate()
    monkeypatch.setattr(
        "services.workflow_orchestrator.get_workflow_orchestrator", lambda: orchestrator
    )
    await tb._process_callback("tok", dict(_CALLBACK))  # tap 1: save still pending
    await tb._process_callback("tok", dict(_CALLBACK))  # tap 2: saved
    orchestrator.release.set()  # tap 1's save now fails
    await asyncio.gather(*list(tb._bg_tasks))

    final_text, final_keyboard = captured["edits"][-1]
    assert "Approved" in final_text
    assert final_keyboard is None
    assert tb._wfo_messages == {}


@pytest.mark.parametrize("exc", [None, ApprovalNotPersisted("not saved")])
async def test_no_per_message_state_is_left_behind(captured, monkeypatch, exc):
    await _press_approve(monkeypatch, _Orchestrator(exc))

    assert tb._wfo_messages == {}


async def test_slow_earlier_handler_leaves_no_state_behind(captured, monkeypatch):
    """Tap 1's Telegram answer is slow, so tap 2 finishes first; nothing may be left over."""
    delays = iter([0.05, 0.0])

    async def slow_answer(token, callback_id, text="", *, show_alert=False):
        await asyncio.sleep(next(delays))
        captured["answers"].append(text)

    monkeypatch.setattr(tb, "_answer_callback", slow_answer)
    monkeypatch.setattr(
        "services.workflow_orchestrator.get_workflow_orchestrator", lambda: _Orchestrator()
    )
    await asyncio.gather(
        tb._process_callback("tok", dict(_CALLBACK)),
        tb._process_callback("tok", dict(_CALLBACK)),
    )
    await asyncio.gather(*list(tb._bg_tasks))

    assert tb._wfo_messages == {}


async def test_slow_earlier_handler_does_not_hide_a_later_failure(captured, monkeypatch):
    """Tap 1's answer is slow; tap 2's save fails. The correction must be the last edit."""
    delays = iter([0.05, 0.0])

    async def slow_answer(token, callback_id, text="", *, show_alert=False):
        await asyncio.sleep(next(delays))
        captured["answers"].append(text)

    monkeypatch.setattr(tb, "_answer_callback", slow_answer)
    monkeypatch.setattr(
        "services.workflow_orchestrator.get_workflow_orchestrator",
        lambda: _Orchestrator(ApprovalNotPersisted("not saved")),
    )
    await asyncio.gather(
        tb._process_callback("tok", dict(_CALLBACK)),
        tb._process_callback("tok", dict(_CALLBACK)),
    )
    await asyncio.gather(*list(tb._bg_tasks))

    final_text, final_keyboard = captured["edits"][-1]
    assert "could not be saved" in final_text
    assert final_keyboard is not None
    assert tb._wfo_messages == {}


async def test_correction_waits_for_a_slow_handler_however_long(captured, monkeypatch):
    """Even if a wait in the helper would time out, the correction still lands last."""
    release = asyncio.Event()

    async def hung_answer(token, callback_id, text="", *, show_alert=False):
        await release.wait()  # Telegram is very slow to answer the callback
        captured["answers"].append(text)

    async def instant_timeout(aw, timeout=None):
        aw.close()  # the slow handler "outlasts" any timeout the helper uses
        raise asyncio.TimeoutError

    proxy = SimpleNamespace(**{k: getattr(asyncio, k) for k in dir(asyncio) if not k.startswith("__")})
    proxy.wait_for = instant_timeout
    monkeypatch.setattr(tb, "asyncio", proxy)
    monkeypatch.setattr(tb, "_answer_callback", hung_answer)
    monkeypatch.setattr(
        "services.workflow_orchestrator.get_workflow_orchestrator",
        lambda: _Orchestrator(ApprovalNotPersisted("not saved")),
    )
    handler = asyncio.ensure_future(tb._process_callback("tok", dict(_CALLBACK)))
    for _ in range(20):
        await asyncio.sleep(0)
    release.set()
    await handler
    await asyncio.gather(*list(tb._bg_tasks))

    final_text, final_keyboard = captured["edits"][-1]
    assert "could not be saved" in final_text
    assert final_keyboard is not None
    assert tb._wfo_messages == {}
