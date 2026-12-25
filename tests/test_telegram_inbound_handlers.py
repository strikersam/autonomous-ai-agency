"""tests/test_telegram_inbound_handlers.py

Coverage for ``telegram_inbound_handlers`` (repo root module, imported by its
real dotted path) with assertions derived from the source:

* ``_handle_big_paste`` returns a **bool** (``False`` when the text fits,
  ``True`` both when ``save_paste`` succeeds *and* when it returns ``None``
  -- the write-failure branch still replies, so it counts as handled).
* ``_route_plain_text`` is async and its only observable side effect is a
  ``telegram_bot._send_message`` call (background execution is fire-and-forget,
  so we never assert on orchestrator completion here).
* Plain-text routing is delegated entirely to ``inbound_router.classify_plain_text``;
  the ``answer_only``/unknown branch is the final ``else`` fall-through.

No patching of ``__builtins__.__import__``: error paths are forced by
monkeypatching the module's own collaborators (``ir`` / ``_tb``), which works
regardless of the uid the tests run under.
"""
from __future__ import annotations

import pytest

import telegram_inbound_handlers as tih
import telegram_bot as tb
from services import inbound_router as ir


@pytest.fixture
def sent(monkeypatch):
    """Capture every ``telegram_bot._send_message`` call, in order."""
    calls: list[tuple[str, int, str]] = []

    async def fake_send_message(bot_token, chat_id, text, *args, **kwargs):
        calls.append((bot_token, chat_id, text))

    monkeypatch.setattr(tb, "_send_message", fake_send_message)
    # The module holds a direct ``import telegram_bot as _tb`` reference, so
    # patching the attribute on the module object is what it sees too.
    monkeypatch.setattr(tih, "_tb", tb)
    return calls


# -- big paste -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_big_paste_returns_false_for_short_text(sent):
    """Text inside the paste budget -> False, nothing sent."""
    assert await tih._handle_big_paste("tok", 42, 7, "short message") is False
    assert sent == []


@pytest.mark.asyncio
async def test_handle_big_paste_returns_true_and_reports_path(sent, monkeypatch, tmp_path):
    """``save_paste`` success -> True, one message naming the output path.

    ``_handle_big_paste`` interpolates the value returned by
    ``ir.save_paste`` straight into the reply, so the pointer text must contain
    that path verbatim -- we stub save_paste to pin the behaviour without
    depending on filesystem write semantics.
    """
    monkeypatch.setattr(ir, "should_big_paste", lambda text: len(text) > 3)
    monkeypatch.setattr(ir, "save_paste", lambda text, workspace_root=None: str(tmp_path / "paste.txt"))

    result = await tih._handle_big_paste("tok", 42, 7, "a\nb\nc")

    assert result is True
    assert len(sent) == 1
    assert sent[0][0] == "tok" and sent[0][1] == 42
    assert str(tmp_path / "paste.txt") in sent[0][2]
    # line_count = newlines + (0 if trailing newline else 1) -> 3
    assert "3 lines" in sent[0][2]


@pytest.mark.asyncio
async def test_handle_big_paste_save_failure_still_replies_and_returns_true(sent, monkeypatch):
    """``save_paste`` -> None is treated as *handled*, not as a no-op."""
    monkeypatch.setattr(ir, "should_big_paste", lambda text: True)
    monkeypatch.setattr(ir, "save_paste", lambda text, workspace_root=None: None)
    monkeypatch.setattr(ir, "DEFAULT_BIG_PASTE_CHARS", 3500, raising=False)
    monkeypatch.setattr(ir, "sanitize_paste_for_preview", lambda text, max_chars=1024: text[:max_chars])

    result = await tih._handle_big_paste("tok", 42, 7, "x" * 5000)

    assert result is True
    assert len(sent) == 1
    assert "Big-paste write failed" in sent[0][2]


# -- plain-text routing -------------------------------------------------------------


@pytest.mark.asyncio
async def test_route_plain_text_answer_only_sends_single_fallback_message(sent, monkeypatch):
    """Unknown/answer_only intent falls through to the final chat-only reply."""
    monkeypatch.setattr(ir, "classify_plain_text", lambda text: "answer_only")

    await tih._route_plain_text("tok", 42, 7, "hello there")

    assert len(sent) == 1
    assert sent[0] == ("tok", 42, sent[0][2])
    assert "Noted (answer_only)" in sent[0][2]
    assert "hello there" in sent[0][2]


@pytest.mark.asyncio
async def test_route_plain_text_empty_text_still_classifies_and_replies(sent, monkeypatch):
    """Empty text is not special-cased: it is classified and routed like any
    other message, so exactly one reply is emitted."""
    monkeypatch.setattr(ir, "classify_plain_text", lambda text: "clarify_needed")

    await tih._route_plain_text("tok", 42, 7, "")

    assert len(sent) == 1
    assert "Need more detail" in sent[0][2]


@pytest.mark.asyncio
async def test_route_plain_text_execute_now_returns_without_awaiting_run(sent, monkeypatch):
    """``execute_now`` replies immediately; the orchestrator run is fire-and-forget.

    We stub the orchestrator so ``execute`` raises: because the coroutine is only
    scheduled as a task, the exception must not propagate out of
    ``_route_plain_text`` and the reply must still be delivered.
    """
    monkeypatch.setattr(ir, "classify_plain_text", lambda text: "execute_now")

    class _Boom:
        async def execute(self, request):
            raise RuntimeError("orchestrator down")

    monkeypatch.setattr(tih, "_get_workflow_orchestrator", lambda: _Boom())

    await tih._route_plain_text("tok", 42, 7, "do the thing")

    assert len(sent) == 1
    assert "launched in background" in sent[0][2]
    assert "execute_now" in sent[0][2]

    # Let the scheduled task run so the swallowed exception is not reported as
    # an unretrieved task error at interpreter shutdown.
    import asyncio
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_route_plain_text_reports_unavailable_orchestrator(sent, monkeypatch):
    """``_get_workflow_orchestrator()`` returning None -> explicit unavailable reply."""
    monkeypatch.setattr(ir, "classify_plain_text", lambda text: "execute_after_approval")
    monkeypatch.setattr(tih, "_get_workflow_orchestrator", lambda: None)

    await tih._route_plain_text("tok", 42, 7, "please run")

    assert len(sent) == 1
    assert "orchestrator module unavailable right now" in sent[0][2]


# -- redirect admin gate ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_redirect_non_admin_is_refused(sent, monkeypatch):
    """Non-admin senders get the admin-only notice and nothing else happens."""
    monkeypatch.setattr(tb, "_is_admin", lambda user_id: False)

    await tih.handle_redirect("tok", 42, 7, ["/redirect", "wfo_1", "do more"])

    assert len(sent) == 1
    assert "/redirect is admin-only" in sent[0][2]


@pytest.mark.asyncio
async def test_handle_redirect_missing_instruction_shows_usage(sent, monkeypatch):
    """Admin with fewer than 3 parts gets the usage hint, not a mutation.

    ``telegram_inbound_handlers`` binds ``_is_admin`` at import time via
    ``from telegram_bot import _is_admin``, so the name it actually resolves is
    the one in *its* namespace -- patching ``telegram_bot._is_admin`` alone
    would have no effect on the already-imported module.
    """
    monkeypatch.setattr(tih, "_is_admin", lambda user_id: True)
    monkeypatch.setattr(tb, "_is_admin", lambda user_id: True)

    await tih.handle_redirect("tok", 42, 7, ["/redirect", "wfo_1"])

    assert len(sent) == 1
    assert "Usage: /redirect" in sent[0][2]


# -- reply-to-decision lookup ------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_reply_to_decision_returns_none_without_store(monkeypatch):
    """No reply_to -> None, and the store is never consulted."""
    called = []
    monkeypatch.setattr(tih, "_get_decisions_store", lambda: called.append(1) or None)

    assert await tih._resolve_reply_to_decision({"chat": {"id": 1}}) is None
    assert called == []


@pytest.mark.asyncio
async def test_resolve_reply_to_decision_swallows_store_exception(monkeypatch):
    """A raising store must degrade to None, never propagate."""
    class _BadStore:
        def lookup_by_message(self, chat_id, telegram_message_id):
            raise RuntimeError("sqlite gone")

    monkeypatch.setattr(tih, "_get_decisions_store", lambda: _BadStore())

    message = {"chat": {"id": 42}, "reply_to_message": {"message_id": 9}}
    assert await tih._resolve_reply_to_decision(message) is None
