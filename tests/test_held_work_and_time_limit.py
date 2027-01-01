"""Held work tells the operator, and a new time limit applies from the next run."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

import telegram_service

import tasks.service as service
import tasks.verification as tv
from packages.config import control_overrides
from runtimes.base import TaskResult
from runtimes.routing import RoutingDecision
from tasks.approval_notice import notify_if_held
from tasks.models import Task, TaskStatus
from tasks.service import TaskExecutionCoordinator, why_a_person_is_asked
from tasks.store import TaskStore
from telegram_service import NotificationDispatcher

RAW = {"judge": {"verdict": "APPROVED"}, "steps": []}
PASSED = tv.TaskVerification(verdict="PASS", verifier="agent:judge")


@pytest.fixture(autouse=True)
def _controls():
    control_overrides.apply_overrides({})
    yield
    control_overrides.apply_overrides({})


@pytest.fixture
def notices(monkeypatch) -> list[str]:
    sent: list[str] = []
    monkeypatch.setattr(NotificationDispatcher, "_notify_telegram", lambda self, text: sent.append(text))
    return sent


class _Runtime:
    def __init__(self) -> None:
        self.limits: list[int] = []

    async def execute(self, spec):
        self.limits.append(spec.timeout_sec)
        result = TaskResult(task_id=spec.task_id, runtime_id="internal_agent", success=True, output="ok",
                            metadata={"raw_result": RAW})
        return result, RoutingDecision(spec.task_id, "general", "internal_agent", None, None, "test")


async def _run(coordinator: TaskExecutionCoordinator, store: TaskStore, **fields) -> Task:
    task = await store.create(Task(owner_id="o@x.com", title="Rotate the *key* store", pending_agent_run=True,
                                   requires_approval=True, execution_approved=True, **fields))
    return await coordinator.execute(task.task_id)


def _held(monkeypatch, module) -> None:
    monkeypatch.setattr(module, "task_verdict", lambda task, raw: (PASSED.model_copy(), None))
    monkeypatch.setattr(module, "approval_reason", lambda raw: "High-risk change verified")


@pytest.fixture(autouse=True)
def a_person_decides(monkeypatch):
    """With full autonomy on the review autopilot decides, and nobody is asked."""
    from packages.config import settings

    monkeypatch.setattr(settings, "agency_full_autonomy_raw", "false")


def _held_task(title: str = "t", **fields) -> Task:
    return Task(owner_id="o", title=title, status=TaskStatus.IN_REVIEW, tags=[tv.HIGH_RISK_TAG],
                review_reason="High-risk change verified",
                verification=PASSED.model_copy(), **fields)


def _telegram_error(text: str) -> str | None:
    """Why Telegram's legacy Markdown parser would refuse *text*; None when it accepts it.

    Outside an entity a backslash escapes ``_ * ` [``. Inside one nothing is escaped,
    and an entity that is never closed refuses the whole message (tdlib parse_markdown).
    """
    i = 0
    while i < len(text):
        if text[i] == "\\" and text[i + 1:i + 2] in ("_", "*", "`", "["):
            i += 2
        elif text[i] in "_*`[":
            end = text.find("]" if text[i] == "[" else text[i], i + 1)
            if end < 0:
                return f"no end for the entity at {i}: {text[i:i + 30]!r}"
            if text[i] == "[" and text[end + 1:end + 2] == "(":
                end = text.find(")", end)
            i = end + 1
        else:
            i += 1
    return None


TITLES = ["Rotate keys", "Rotate the *key* store", "fix *.py glob", "edit key_store.py", "a `tick and [bracket"]


@pytest.mark.parametrize("title", TITLES)
@pytest.mark.parametrize("url", ["https://demo.example.com", ""])
def test_telegram_accepts_the_notice(monkeypatch, notices, title, url):
    monkeypatch.setenv("PUBLIC_URL", url)
    task = _held_task(title)
    notify_if_held(task)
    [text] = notices
    assert _telegram_error(text) is None, text
    assert task.task_id in text and "High-risk change verified" in text
    assert (f"[Open the task](https://demo.example.com/v5/work?task={task.task_id})" in text) is bool(url)


GATED = [*({"title": t} for t in TITLES), {"owner_id": "o`p_"}, {"agent_id": "agent_x1`"}, {"task_type": "quick_note"},
         {"description": "_*a`[" * 900, "owner_id": "o`p_"}, {"tags": ["risk:a_b", "x" * 40]}]


@pytest.mark.parametrize("fields", GATED)
@pytest.mark.parametrize("url", ["https://demo.example.com", ""])
async def test_the_request_before_a_run_leaves_and_is_accepted(monkeypatch, fields, url):
    """Through execute() and the real sender, up to the network."""
    sent: list[dict] = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(reply), **kw))
    monkeypatch.setattr(telegram_service, "threading", SimpleNamespace(
        Thread=lambda target, daemon: SimpleNamespace(start=target)))
    monkeypatch.setattr(NotificationDispatcher, "__init__",
                        lambda self: self.__dict__.update(telegram_token=str(1), telegram_chat_ids=[1]))
    monkeypatch.setenv("PUBLIC_URL", url)
    store = TaskStore()
    task = Task(**{"owner_id": "o@x.com", "title": "Deploy", "requires_approval": True, "pending_agent_run": True,
                   **fields})
    await store.create(task)
    await TaskExecutionCoordinator(store=store, runtime_manager=_Runtime()).execute(task.task_id)
    [message] = sent
    text = message["text"]
    assert _telegram_error(text) is None, text
    assert why_a_person_is_asked(task)[2:-1] in text.replace("\\", "") and "Tap" in text
    assert (f"(https://demo.example.com/v5/work?task={task.task_id})" in text) is bool(url)
    assert len(text.replace("\\", "")) < 4096


def test_the_notice_hides_secrets_and_stays_short(notices):
    task = _held_task()
    task.review_reason = "token=supersecretvalue123 " + "x" * 5000
    notify_if_held(task)
    assert "supersecretvalue123" not in notices[0] and len(notices[0]) < 1000


@pytest.mark.parametrize("fields", [{"status": TaskStatus.BLOCKED}, {"status": TaskStatus.DONE}, {"tags": ["x"]},
                                    {"verification": None}])
def test_no_notice_for_work_that_is_not_held(notices, fields):
    notify_if_held(_held_task().model_copy(update=fields))
    assert notices == []


async def test_a_result_that_is_dropped_is_not_announced(monkeypatch, notices):
    _held(monkeypatch, service)

    async def fenced_out(*_args) -> bool:
        return False

    monkeypatch.setattr(service._runs, "settle", fenced_out)
    store = TaskStore()
    await _run(TaskExecutionCoordinator(store=store, runtime_manager=_Runtime()), store)
    assert not [n for n in notices if "waiting for your approval" in n]


async def test_a_task_with_all_its_tags_stays_readable_when_held(monkeypatch, notices):
    _held(monkeypatch, service)
    store = TaskStore()
    task = await _run(TaskExecutionCoordinator(store=store, runtime_manager=_Runtime()), store,
                      tags=[f"t{i}" for i in range(20)])
    saved = await store.get(task.task_id)
    assert len(saved.tags) == 20 and tv.HIGH_RISK_TAG in saved.tags


async def test_a_change_during_a_run_leaves_that_run_its_own_limit(monkeypatch):
    class _Changes(_Runtime):
        async def execute(self, spec):
            control_overrides.apply_overrides({"TASK_EXECUTION_TIMEOUT_SEC": "3600"})
            other = await store.create(Task(owner_id="o@x.com", title="Other", pending_agent_run=False))
            await coordinator.execute(other.task_id)
            await asyncio.sleep(10)

    monkeypatch.setattr(service.settings, "task_execution_timeout_sec_raw", "0.2")
    store = TaskStore()
    coordinator = TaskExecutionCoordinator(store=store, runtime_manager=_Changes())
    task = await _run(coordinator, store)
    assert "timed out after 0s" in task.error_message


async def test_a_dispatched_high_risk_run_tells_the_operator(monkeypatch, notices):
    _held(monkeypatch, service)
    store = TaskStore()
    task = await _run(TaskExecutionCoordinator(store=store, runtime_manager=_Runtime()), store)
    assert task.status is TaskStatus.IN_REVIEW and tv.HIGH_RISK_TAG in task.tags
    held = [n for n in notices if "waiting for your approval" in n]
    assert len(held) == 1 and task.task_id in held[0]


def test_a_failing_notice_never_breaks_the_task(monkeypatch):
    def boom(self, text):
        raise RuntimeError("telegram down")

    monkeypatch.setattr(NotificationDispatcher, "_notify_telegram", boom)
    notify_if_held(_held_task())


async def test_a_new_time_limit_applies_from_the_next_run():
    store, runtime = TaskStore(), _Runtime()
    coordinator = TaskExecutionCoordinator(store=store, runtime_manager=runtime)
    await _run(coordinator, store)
    control_overrides.apply_overrides({"TASK_EXECUTION_TIMEOUT_SEC": "3600"})
    await _run(coordinator, store)
    assert runtime.limits[-1] == 3600 and runtime.limits[0] != 3600


async def test_a_limit_set_in_code_is_kept():
    store, runtime = TaskStore(), _Runtime()
    coordinator = TaskExecutionCoordinator(store=store, runtime_manager=runtime, execution_timeout_s=45)
    control_overrides.apply_overrides({"TASK_EXECUTION_TIMEOUT_SEC": "3600"})
    await _run(coordinator, store)
    assert runtime.limits == [45]


@pytest.mark.parametrize("bad", ["", "abc", "0", "-5", "nan", "inf"])
def test_an_unusable_limit_falls_back_to_ten_minutes(monkeypatch, bad):
    from packages.config.settings import Settings

    monkeypatch.setenv("TASK_EXECUTION_TIMEOUT_SEC", bad)
    assert Settings().task_execution_timeout_sec == 600


async def test_with_full_autonomy_nobody_is_asked_about_work_the_reviewer_decides(monkeypatch, notices):
    from packages.config import settings

    monkeypatch.setattr(settings, "agency_full_autonomy_raw", "true")
    asked: list[str] = []
    monkeypatch.setattr(TaskExecutionCoordinator, "_notify_execution_gate", staticmethod(lambda t: asked.append(t.title)))
    notify_if_held(_held_task())
    store = TaskStore()
    for title in ("Deploy", "Buy more credits"):
        task = await store.create(Task(owner_id="o", title=title, task_type="deploy", pending_agent_run=True))
        await TaskExecutionCoordinator(store=store, runtime_manager=_Runtime()).execute(task.task_id)
        saved = await store.get(task.task_id)
        assert saved.requires_approval and not saved.execution_approved
    assert notices == [] and asked == ["Buy more credits"]
