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


@pytest.mark.asyncio
async def test_resolve_reply_to_decision_returns_store_hit(monkeypatch):
    """A healthy store's lookup result is passed straight back to the caller."""
    class _GoodStore:
        def lookup_by_message(self, chat_id, telegram_message_id):
            return {"decision_id": "dec_1", "run_id": "wfo_1"}

    monkeypatch.setattr(tih, "_get_decisions_store", lambda: _GoodStore())

    message = {"chat": {"id": 42}, "reply_to_message": {"message_id": 9}}
    assert await tih._resolve_reply_to_decision(message) == {
        "decision_id": "dec_1", "run_id": "wfo_1"
    }


@pytest.mark.asyncio
async def test_resolve_reply_to_decision_none_when_ids_missing(monkeypatch):
    """chat id or parent message id of 0 short-circuits before any store access."""
    monkeypatch.setattr(tih, "_get_decisions_store", lambda: pytest.fail("store consulted"))

    assert await tih._resolve_reply_to_decision(
        {"chat": {"id": 0}, "reply_to_message": {"message_id": 9}}
    ) is None
    assert await tih._resolve_reply_to_decision(
        {"chat": {"id": 42}, "reply_to_message": {}}
    ) is None


# -- execute-now background task is observable, not merely awaited-away ----------------


@pytest.mark.asyncio
async def test_route_plain_text_execute_now_runs_orchestrator_in_tracked_task(sent, monkeypatch):
    """The fire-and-forget coroutine is registered in ``telegram_bot._bg_tasks``.

    Instead of sleeping, we await the exact task handle the module puts in the
    shared set, which proves ``orchestrator.execute`` was really invoked.
    """
    import asyncio

    monkeypatch.setattr(ir, "classify_plain_text", lambda text: "execute_now")

    seen: list = []

    class _Orch:
        async def execute(self, request):
            seen.append(request)

            class _Run:
                run_id = "wfo_1"
                status = "running"

            return _Run()

    monkeypatch.setattr(tih, "_get_workflow_orchestrator", lambda: _Orch())

    await tih._route_plain_text("tok", 42, 7, "ship it")

    tasks = list(getattr(tb, "_bg_tasks", set()))
    assert tasks, "module did not register a background task"
    await asyncio.gather(*tasks)

    assert len(sent) == 1
    assert "launched in background" in sent[0][2]
    assert len(seen) == 1
    assert seen[0].request == "ship it"
    assert seen[0].user_id == "telegram:7"
    assert seen[0].metadata["source"] == "telegram_plain_text"
    assert seen[0].metadata["intent"] == "execute_now"


# -- /paste command -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_paste_non_admin_is_refused(sent, monkeypatch):
    monkeypatch.setattr(tih, "_is_admin", lambda user_id: False)

    await tih.handle_paste("tok", 42, 7, ["/paste", "/tmp/paste.txt"])

    assert len(sent) == 1
    assert "/paste is admin-only" in sent[0][2]


@pytest.mark.asyncio
async def test_handle_paste_usage_when_no_path_sent(sent, monkeypatch):
    monkeypatch.setattr(tih, "_is_admin", lambda user_id: True)

    await tih.handle_paste("tok", 42, 7, ["/paste"])

    assert len(sent) == 1
    assert "Usage: /paste <path>" == sent[0][2]


@pytest.mark.asyncio
async def test_handle_paste_rejects_relative_path(sent, monkeypatch):
    monkeypatch.setattr(tih, "_is_admin", lambda user_id: True)

    await tih.handle_paste("tok", 42, 7, ["/paste", "relative/paste.txt"])

    assert len(sent) == 1
    assert "Path must be absolute." == sent[0][2]


@pytest.mark.asyncio
async def test_handle_paste_missing_file_reports_not_found(sent, monkeypatch, tmp_path):
    monkeypatch.setattr(tih, "_is_admin", lambda user_id: True)
    missing = str(tmp_path / "nope.txt")

    await tih.handle_paste("tok", 42, 7, ["/paste", missing])

    assert len(sent) == 1
    assert "Not found" in sent[0][2]


@pytest.mark.asyncio
async def test_handle_paste_read_error_is_reported_not_raised(sent, monkeypatch, tmp_path):
    """OSError from the reader degrades to a single 'read failed' reply.

    The error path is forced by monkeypatching ``pathlib.Path.read_text`` (the
    class ``handle_paste`` imports locally), not by chmod -- tests may run as
    root, where permission bits do not deny access.
    """
    from pathlib import Path

    monkeypatch.setattr(tih, "_is_admin", lambda user_id: True)
    target = tmp_path / "paste.txt"
    target.write_text("body", encoding="utf-8")

    def _boom(self, *args, **kwargs):
        raise OSError("EIO: simulated read failure")

    monkeypatch.setattr(Path, "read_text", _boom)

    await tih.handle_paste("tok", 42, 7, ["/paste", str(target)])

    assert len(sent) == 1
    assert "read failed:" in sent[0][2]


@pytest.mark.asyncio
async def test_handle_paste_short_body_is_delivered_whole(sent, monkeypatch, tmp_path):
    monkeypatch.setattr(tih, "_is_admin", lambda user_id: True)
    monkeypatch.setattr(ir, "sanitize_paste_for_preview", lambda body, max_chars=700: body)
    target = tmp_path / "paste.txt"
    target.write_text("tiny paste", encoding="utf-8")

    await tih.handle_paste("tok", 42, 7, ["/paste", str(target)])

    assert len(sent) == 1
    assert "truncated" not in sent[0][2]
    assert "tiny paste" in sent[0][2]
