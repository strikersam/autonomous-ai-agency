"""Held work tells the operator, and a new time limit applies from the next run."""
from __future__ import annotations

import pytest

import tasks.service as service
import tasks.verification as tv
from packages.config import control_overrides
from runtimes.base import TaskResult
from runtimes.routing import RoutingDecision
from tasks.approval_notice import notify_held
from tasks.models import Task, TaskStatus
from tasks.service import TaskExecutionCoordinator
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
    monkeypatch.setattr(module, "verification_from_run", lambda raw: PASSED.model_copy())
    monkeypatch.setattr(module, "approval_reason", lambda raw: "High-risk change verified")


def test_direct_settling_of_high_risk_work_tells_the_operator(monkeypatch, notices):
    _held(monkeypatch, tv)
    task = Task(owner_id="o", title="t", status=TaskStatus.IN_PROGRESS)
    tv.settle_success(task, RAW, actor="runtime:internal_agent")
    assert task.status is TaskStatus.IN_REVIEW
    assert len(notices) == 1 and task.task_id in notices[0] and "High-risk change verified" in notices[0]


async def test_a_dispatched_high_risk_run_tells_the_operator(monkeypatch, notices):
    _held(monkeypatch, service)
    store = TaskStore()
    task = await _run(TaskExecutionCoordinator(store=store, runtime_manager=_Runtime()), store)
    assert task.status is TaskStatus.IN_REVIEW and tv.HIGH_RISK_TAG in task.tags
    held = [n for n in notices if "waiting for your approval" in n]
    assert len(held) == 1 and task.task_id in held[0] and r"\*key\*" in held[0]


def test_a_failing_notice_never_breaks_the_task(monkeypatch):
    def boom(self, text):
        raise RuntimeError("telegram down")

    monkeypatch.setattr(NotificationDispatcher, "_notify_telegram", boom)
    notify_held(Task(owner_id="o", title="t"), "why")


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
