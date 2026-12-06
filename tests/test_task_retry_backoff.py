"""Re-queued tasks wait out a backoff instead of retrying inside the same outage."""
from __future__ import annotations

import time

import pytest

from tasks import service as svc
from tasks.models import Task, TaskStatus
from tasks.store import TaskStore


def _service():
    s = svc.TaskExecutionCoordinator.__new__(svc.TaskExecutionCoordinator)
    return s


def _task() -> Task:
    t = Task(title="t", owner_id="u1", status=TaskStatus.IN_PROGRESS)
    t.pending_agent_run = False
    return t


def test_backoff_grows_and_is_capped():
    d = [svc.retry_backoff_s(n) for n in range(0, 8)]
    assert d[0] >= 60
    assert d == sorted(d)
    assert d[-1] <= svc._RETRY_BACKOFF_MAX_S


def test_requeue_sets_not_before_in_future():
    s = _service()
    t = _task()
    before = time.time()
    s._requeue_or_block_unavailable(t, RuntimeError("boom"), what="Transient provider/sandbox error")
    assert t.pending_agent_run is True
    assert t.retry_not_before is not None and t.retry_not_before >= before + 60


def test_later_attempts_wait_longer():
    s = _service()
    t = _task()
    s._requeue_or_block_unavailable(t, RuntimeError("a"), what="x")
    first = t.retry_not_before - time.time()
    s._requeue_or_block_unavailable(t, RuntimeError("b"), what="x")
    second = t.retry_not_before - time.time()
    assert second > first


@pytest.mark.asyncio
async def test_list_pending_skips_deferred_tasks():
    store = TaskStore()
    due = Task(title="due", owner_id="u1", status=TaskStatus.TODO)
    due.pending_agent_run = True
    waiting = Task(title="waiting", owner_id="u1", status=TaskStatus.TODO)
    waiting.pending_agent_run = True
    waiting.retry_not_before = time.time() + 600
    past = Task(title="past", owner_id="u1", status=TaskStatus.TODO)
    past.pending_agent_run = True
    past.retry_not_before = time.time() - 5
    for t in (due, waiting, past):
        await store.create(t)
    ids = {t.task_id for t in await store.list_pending(limit=10)}
    assert ids == {due.task_id, past.task_id}


def test_human_retry_clears_deferral():
    t = _task()
    t.retry_not_before = time.time() + 600
    svc.clear_retry_deferral(t)
    assert t.retry_not_before is None
