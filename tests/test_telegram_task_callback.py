"""Telegram inline-button callbacks for the task pre-execution gate.

Regression: ``_process_task_callback`` used ``await workflow.approve_execution(...)``
even though ``approve_execution`` is synchronous — awaiting its ``Task`` return
value raised ``TypeError`` before the store update, so tapping Approve/Reject in
Telegram showed an error toast and never persisted the decision.
"""
from __future__ import annotations

import pytest

import telegram_bot
from tasks.models import Task, TaskStatus
from tasks.service import TaskWorkflowService
from tasks.store import TaskStore
from tasks.approval_notice import request_token


@pytest.fixture(autouse=True)
def a_person_decides(monkeypatch):
    """With full autonomy on the reviewer decides, and no buttons are sent."""
    monkeypatch.setattr("packages.config.settings.agency_full_autonomy_raw", "false")


class _Recorder:
    def __init__(self) -> None:
        self.answers: list[str | None] = []
        self.edits: list[str] = []

    async def answer(self, bot_token, callback_id, text=None):
        self.answers.append(text)

    async def edit(self, bot_token, chat_id, message_id, text):
        self.edits.append(text)


@pytest.fixture()
def store() -> TaskStore:
    return TaskStore()


@pytest.fixture()
def recorder(monkeypatch, store) -> _Recorder:
    rec = _Recorder()
    monkeypatch.setattr(telegram_bot, "_answer_callback", rec.answer)
    monkeypatch.setattr(telegram_bot, "_edit_message", rec.edit)
    # _process_task_callback does a lazy `from tasks.service import TaskWorkflowService`
    # and constructs it with no args; bind it to this test's in-memory store.
    import tasks.service as tasks_service

    monkeypatch.setattr(
        tasks_service, "TaskWorkflowService",
        lambda **_kw: TaskWorkflowService(store=store),
    )
    return rec


async def _parked_task(store: TaskStore) -> Task:
    task = Task(
        owner_id="o@x.com",
        title="Deploy to production",
        requires_approval=True,
        pending_agent_run=False,  # parked by the dispatcher's gate
    )
    await store.create(task)
    return task


@pytest.mark.asyncio
async def test_approve_button_approves_and_requeues(store, recorder):
    task = await _parked_task(store)

    await telegram_bot._process_task_callback(
        "tok", "cb1", 1, 2, "task_approve", f"{task.task_id}:{request_token(task)}",
    )

    updated = await store.get(task.task_id)
    assert updated.execution_approved is True
    assert updated.status is TaskStatus.IN_PROGRESS
    assert updated.pending_agent_run is True  # dispatcher will pick it up
    assert recorder.answers == ["Approved ✅"]
    assert recorder.edits and "Approved" in recorder.edits[0]


@pytest.mark.asyncio
async def test_reject_button_moves_task_to_wont_do(store, recorder):
    task = await _parked_task(store)

    await telegram_bot._process_task_callback(
        "tok", "cb1", 1, 2, "task_reject", f"{task.task_id}:{request_token(task)}",
    )

    updated = await store.get(task.task_id)
    # Reject is a human decision → terminal WONT_DO, not BLOCKED/FAILED.
    assert updated.execution_approved is False
    assert updated.status is TaskStatus.WONT_DO
    assert updated.pending_agent_run is False
    # The reason is preserved in the decision log entry.
    assert any(
        "Rejected via Telegram" in (e.message or "")
        for e in updated.execution_log
    )
    assert recorder.answers == ["Rejected ❌"]


@pytest.mark.asyncio
async def test_unknown_task_id_answers_not_found(store, recorder):
    await telegram_bot._process_task_callback(
        "tok", "cb1", 1, 2, "task_approve", "task_does_not_exist",
    )

    assert recorder.answers == ["Task not found."]


@pytest.mark.asyncio
async def test_callback_parser_routes_task_prefix():
    assert telegram_bot._parse_callback("task:approve:task_abc") == ("task_approve", "task_abc")
    assert telegram_bot._parse_callback("task:reject:task_abc") == ("task_reject", "task_abc")


@pytest.mark.asyncio
async def test_non_admin_tap_gets_visible_alert_not_silent_toast(monkeypatch):
    """A non-admin tapping Approve must get a modal (show_alert), not silence.

    Regression: the admin gate answered with a plain toast and returned without
    editing the message — the ONLY callback path that leaves the message
    untouched — so a denied tap looked like a dead button ("clicking does
    nothing"). This is the exact failure an operator hits when they set
    TELEGRAM_ALLOWED_USER_IDS but not TELEGRAM_ADMIN_USER_IDS: the approval card
    is delivered (delivery falls back to ALLOWED) but acting on it needs ADMIN.
    """
    monkeypatch.setattr(telegram_bot, "ALLOWED_USER_IDS", {42})
    monkeypatch.setattr(telegram_bot, "ADMIN_USER_IDS", set())  # nobody is admin

    captured: dict = {}

    async def fake_answer(bot_token, callback_id, text="", *, show_alert=False):
        captured["text"] = text
        captured["show_alert"] = show_alert

    monkeypatch.setattr(telegram_bot, "_answer_callback", fake_answer)

    await telegram_bot._process_callback("tok", {
        "id": "cb1",
        "from": {"id": 42},
        "message": {"chat": {"id": 100}, "message_id": 7},
        "data": "task:approve:task_abc",
    })

    assert captured.get("show_alert") is True
    assert "TELEGRAM_ADMIN_USER_IDS" in captured.get("text", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["task_approve", "task_reject"])
@pytest.mark.parametrize("change", [
    {"description": "Something else entirely"}, {"prompt": "rm"}, {"agent_id": "agent_other"}, {"goal": "Another goal"},
    {"blocked_reason": "A side effect has an unknown outcome"},
    {"execution_approved": True}, {"status": TaskStatus.DONE}, {"requires_approval": False}, None])
async def test_a_button_on_an_outdated_message_decides_nothing(store, recorder, action, change):
    task = await _parked_task(store)
    token = request_token(task) if change else ""  # None: a button from before tokens
    for name, value in (change or {}).items():
        setattr(task, name, value)
    await store.update(task)
    before = (await store.get(task.task_id)).as_dict()

    await telegram_bot._process_task_callback("tok", "cb1", 1, 2, action, f"{task.task_id}:{token}")

    assert (await store.get(task.task_id)).as_dict() == before
    assert "Nothing was decided" in recorder.edits[0]


@pytest.fixture()
def requests_sent(monkeypatch) -> list:
    from telegram_service import NotificationDispatcher

    sent: list = []
    monkeypatch.setattr(NotificationDispatcher, "__init__",
                        lambda self: self.__dict__.update(telegram_token=str(1), telegram_chat_ids=[1]))
    monkeypatch.setattr(NotificationDispatcher, "_send_telegram_keyboard",
                        lambda self, _text, keys: sent.append(keys[0][0]["callback_data"]))
    return sent


async def _park(store: TaskStore, task_id: str) -> None:
    from tasks.service import TaskExecutionCoordinator

    task = await store.get(task_id)
    task.pending_agent_run = True
    await store.update(task)
    await TaskExecutionCoordinator(store=store, runtime_manager=object()).execute(task_id)


async def _press(data: str) -> None:
    await telegram_bot._process_task_callback("tok", "cb1", 1, 2, *telegram_bot._parse_callback(data))


@pytest.mark.asyncio
async def test_the_button_that_is_sent_is_the_one_that_works(store, recorder, requests_sent):
    task = await _parked_task(store)
    await _park(store, task.task_id)
    await _park(store, task.task_id)  # unchanged: no second message
    [data] = requests_sent
    assert len(data.encode()) <= 64  # Telegram's limit
    await _press(data)
    assert (await store.get(task.task_id)).execution_approved is True


@pytest.mark.asyncio
@pytest.mark.parametrize("by", ["parking again", "pressing the old button"])
async def test_a_changed_request_gets_a_new_message_that_works(store, recorder, requests_sent, by):
    task = await _parked_task(store)
    await _park(store, task.task_id)
    changed = await store.get(task.task_id)
    changed.description = "Deploy to staging instead"
    await store.update(changed)
    await (_park(store, task.task_id) if by == "parking again" else _press(requests_sent[0]))
    old, new = requests_sent
    assert old != new and not (await store.get(task.task_id)).execution_approved
    await _press(new)
    assert (await store.get(task.task_id)).execution_approved is True


@pytest.mark.asyncio
async def test_an_old_button_does_not_answer_the_question_after_a_crash(store, recorder, requests_sent):
    task = await _parked_task(store)
    await _park(store, task.task_id)
    parked = await store.get(task.task_id)
    parked.add_log("Run parked", event_type="run_parked", actor="system", task_status=parked.status)
    await store.update(parked)
    await _press(requests_sent[0])
    assert not (await store.get(task.task_id)).execution_approved
