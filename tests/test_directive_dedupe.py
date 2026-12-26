"""CEO directives reworded every cycle must not each become a task (2026-12-22)."""
from __future__ import annotations

import json
import time

import pytest

from tasks.automation import TaskAutomationService
from tasks.directive_dedupe import LLM_DIRECTIVE_TAG, repeats_llm_directive, same_work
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
    ("Evaluate Ollama v0.40.25-rc0 for platform upgrade", "Evaluate Ollama v0.40.25-rc0 for local-llm-server", True),
    ("Remove TODO marker in log_watcher.py:487", "Resolve TODO/FIXME marker in log_watcher.py:487", True),
    ("Fix login bug on web", "Fix login bug on mobile", False),
    ("Health: Autonomous AI Agency (self)", "Improve: Autonomous AI Agency (self)", False),
    ("Enable rate limiting on proxy", "Disable rate limiting on proxy", False),
    ("Add dark mode to dashboard", "Remove dark mode from dashboard", False),
    ("Improve test coverage for router", "Improve test coverage for scheduler", False),
    ("Security: SQL injection in login handler", "Security: SQL injection in search handler", False),
    ("Document auth router endpoints", "Test auth router endpoints", False),
    ("Diagnose Telegram webhook error", "Fix Telegram webhook error", False),
    ("Fix crash in handler.rs parser", "Fix crash in lexer.rs parser", False),
    ("Fix C++ build", "Fix C build", False),
    ("Update changelog for 5.0.0", "Update docs for 5.0.0", False),
    ("Fix login crash in 5.0.0", "Fix login timeout in 5.0.0", False),
    ("Review changelog for 5.0.0", "Review docs for 5.0.0", False),
    ("Review Ollama 0.40.25 installer", "Review Ollama 0.40.25 licence", False),
    ("Review changes in 5.0.0 for router", "Review changes in 5.0.0 for scheduler", False),
    ("Evaluate Ollama v0.40.25", "Evaluate Redis v0.40.25", False),
    ("Evaluate Ollama v0.40.22-rc1 release notes for compatibility",
     "Review Ollama v0.40.22-rc1 for local-llm-server", True),
    ("Investigate PostgreSQL 16.1 for deadlocks under concurrent writes",
     "Investigate PostgreSQL 16.1 for missing rows after replication failover", False),
    ("Evaluate Ollama v0.40.22-rc1 for sandbox isolation",
     "Review Ollama v0.40.22-rc1 for credential handling", False),
    ("Review Ollama 0.40.25 for security, then upgrade production", "Evaluate Ollama 0.40.25", False),
    ("Evaluate Ollama 0.40.25 and upgrade", "Evaluate Ollama 0.40.25", False),
    ("Evaluate Node.js v22.1 for platform upgrade", "Evaluate Node.js v22.1 for local-llm-server", True),
    ("Evaluate Node.js v22.1", "Evaluate Next.js v22.1", False),
    ("Evaluate React 19.1", "Evaluate React Native 19.1", False),
    ("Increase test coverage for router", "Add test coverage for router", True),
    ("Increase request timeout for scheduler jobs", "Decrease request timeout for scheduler jobs", False),
    ("", "", False),
    ("Fix", "Resolve", False),
])
def test_same_work(a, b, same):
    assert same_work(a, b) is same and same_work(b, a) is same


async def _run(store, name=REWORDED, tags=("agency", "dev", LLM_DIRECTIVE_TAG)):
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


async def test_only_llm_directives_of_the_same_company_are_skipped():
    store = TaskStore()
    await _existing(store, TaskStatus.TODO)
    assert await _run(store, tags=("agency", "dev")) is not None  # owner request or periodic job
    assert await _run(store, tags=("agency", "dev", LLM_DIRECTIVE_TAG, "company:acme")) is not None
    assert await _run(store, tags=("company-agency",)) is not None


async def test_a_periodic_job_is_never_skipped_even_with_the_same_title():
    store = TaskStore()
    title = "agency: Health: Autonomous AI Agency (self)"
    for _ in range(2):
        task = await _run(store, title, ("agency", "scout", "company:self"))
        assert task is not None
        task.status = TaskStatus.DONE  # while it is open, the schedule waits for it
        await store.update(task)


def _llm(*titles):
    from agent.agency import _parse_ceo_directives

    return _parse_ceo_directives(json.dumps([{"role": "dev", "title": t, "instruction": "x"} for t in titles]), 1)


def test_two_rewordings_in_one_cycle_are_one_directive():
    first, again, other = _llm("Fix Telegram webhook config error in llm-wiki",
                               "Fix llm-wiki Telegram webhook Render env error", "Add dark mode")
    assert repeats_llm_directive(again, [first])
    assert not repeats_llm_directive(other, [first])
    again.tags = []  # not written by the LLM
    assert not repeats_llm_directive(again, [first])


def test_the_agency_forwards_the_llm_tag_to_the_job(monkeypatch):
    from types import SimpleNamespace

    from agent.agency import Agency
    from agent.ceo_playbook import role_of

    created = {}
    scheduler = SimpleNamespace(create=lambda **kw: created.update(kw) or SimpleNamespace(job_id="j"))
    monkeypatch.setattr("packages.scheduler.scheduler.get_scheduler", lambda: scheduler)
    directive = _llm("Ship it")[0]
    directive.tags.append("other")
    Agency._dispatch_directive(SimpleNamespace(), directive)
    assert LLM_DIRECTIVE_TAG in created["tags"] and "other" not in created["tags"]
    assert role_of(SimpleNamespace(tags=created["tags"])) == "dev"
