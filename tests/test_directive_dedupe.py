"""CEO directives reworded every cycle must not each become a task (2026-12-22)."""
from __future__ import annotations

import time

import pytest

from tasks.automation import TaskAutomationService
from tasks.directive_dedupe import OWNER_REQUESTED_TAG, same_work
from tasks.models import Task, TaskStatus
from tasks.store import TaskStore

WEBHOOK = "agency: Fix Telegram webhook config error in llm-wiki"
REWORDED = "agency: Fix llm-wiki Telegram webhook Render env error"


class _Job:
    def __init__(self, name, tags):
        self.job_id, self.name, self.tags = f"job_{abs(hash((name, *tags)))}", name, tags
        self.cron, self.instruction = "* * * * *", "do it"


@pytest.mark.parametrize("a, b, same", [
    (WEBHOOK, REWORDED, True),
    (WEBHOOK, "agency: Fix Telegram webhook config error in llm\u2011wiki", True),
    ("Clean up TODO/FIXME markers in log_watcher.py", "Address TODO/FIXME marker in log_watcher.py:487", True),
    ("Fix issue #41", "Fix issue #42", False),
    ("Add test coverage for a.py", "Add test coverage for b.py", False),
    ("Evaluate Ollama v0.40.22-rc1 release", "Evaluate Ollama v0.40.25-rc0 release", False),
    ("Fix login bug on web", "Fix login bug on mobile", False),
    ("", "", False),
    ("Fix", "Resolve", False),
])
def test_same_work(a, b, same):
    assert same_work(a, b) is same and same_work(b, a) is same


async def _run(store, name=REWORDED, tags=("agency", "dev")):
    return await TaskAutomationService(store=store).handle_scheduled_job(_Job(name, list(tags)))


async def _existing(store, status, *, tags=("agency", "dev"), age=0.0):
    task = await store.create(Task(owner_id="system", title=WEBHOOK, status=status, tags=list(tags)))
    task.updated_at = time.time() - age
    store._mem[task.task_id] = task.model_dump(mode="json")  # bypass update()'s touch()
    return task


@pytest.mark.parametrize("status", [TaskStatus.TODO, TaskStatus.BLOCKED, TaskStatus.IN_PROGRESS])
async def test_a_reworded_directive_is_skipped_while_one_is_open(status):
    store = TaskStore()
    await _existing(store, status, age=30 * 86400)
    assert await _run(store) is None
    assert len(await store.list_all()) == 1


@pytest.mark.parametrize("status", [TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.WONT_DO])
async def test_it_may_return_a_day_after_the_last_one_ended(status):
    store = TaskStore()
    await _existing(store, status, age=3600)
    assert await _run(store) is None

    store = TaskStore()
    await _existing(store, status, age=2 * 86400)
    assert await _run(store) is not None


async def test_owner_requests_other_companies_and_other_jobs_are_never_skipped():
    store = TaskStore()
    await _existing(store, TaskStatus.TODO)
    assert await _run(store, tags=("agency", "dev", OWNER_REQUESTED_TAG)) is not None
    assert await _run(store, tags=("agency", "dev", "company:acme")) is not None
    assert await _run(store, tags=("company-agency",)) is not None


def test_the_agency_forwards_the_owner_tag_to_the_job(monkeypatch):
    from types import SimpleNamespace

    from agent.agency import Agency, AgentDirective, AgentRole

    created = {}
    scheduler = SimpleNamespace(create=lambda **kw: created.update(kw) or SimpleNamespace(job_id="j"))
    monkeypatch.setattr("packages.scheduler.scheduler.get_scheduler", lambda: scheduler)
    directive = AgentDirective(directive_id="d", role=list(AgentRole)[0], title="Ship it",
                               instruction="x", tags=[OWNER_REQUESTED_TAG, "other"])
    Agency._dispatch_directive(SimpleNamespace(), directive)
    assert OWNER_REQUESTED_TAG in created["tags"] and "other" not in created["tags"]
