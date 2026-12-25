"""Rule 49, two cases the user decided on 2026-12-25.

An approved report from a scheduled scan counts as done although no file changed, and changed
files count as done only once they are in a pull request.
"""
from __future__ import annotations

import copy

import pytest

from agent.agency import Agency
from packages.config import control_overrides
from runtimes.base import TaskResult
from services.company_agency import COMPANY_SCHEDULES
from tasks import independent_verifier
from tasks.models import Task, TaskStatus
from tasks.review_autopilot import run_review_autopilot
from tasks.service import TaskExecutionCoordinator
from tasks.store import TaskStore
from tasks.verification import REPORT_ONLY_TAG, is_report_task, settle_success, task_verdict, verification_from_run

PR = "https://github.com/acme/app/pull/7"
APPROVED = {"verdict": "APPROVED", "security": "PASS", "correctness": "PASS", "notes": "ok"}
REPORT = {
    "plan": {"goal": "scan", "steps": [{"id": 1, "type": "analyze", "description": "scan"}]},
    "steps": [{"description": "scan", "status": "applied", "changed_files": [],
               "observations": [{"tool": "finish", "result": "HTTP 200 on all 3 pages; TLS valid until May."}]}],
    "judge": APPROVED, "commits": [], "pr_url": None,
}
CODE = {
    "steps": [{"description": "fix", "status": "applied", "changed_files": ["a.py"],
               "executed_checks": ["pytest -x tests/test_a.py: passed"],
               "check_results": [{"check_id": "unit:pytest", "status": "passed", "files": ["a.py"]}]}],
    "judge": APPROVED, "commits": ["abc123"], "pr_url": None,
}


@pytest.fixture(autouse=True)
def _controls():
    control_overrides.apply_overrides({})
    yield
    control_overrides.apply_overrides({})


def _task(report: bool = False, **kw) -> Task:
    return Task(owner_id="system", title="t", status=TaskStatus.IN_PROGRESS, agent_id="dev",
                source=kw.pop("source", "scheduler"), tags=[REPORT_ONLY_TAG] if report else [], **kw)


async def _finish(task: Task, raw: dict) -> Task:
    store = TaskStore()
    await store.create(task)
    result = TaskResult(runtime_id="internal_agent", task_id=task.task_id, success=True, output="report",
                        metadata={"raw_result": copy.deepcopy(raw)})
    await TaskExecutionCoordinator(store=store)._apply_result(task, None, result)
    return task


def _with(raw: dict, **changes) -> dict:
    return {**copy.deepcopy(raw), **changes}


# ── reports ──────────────────────────────────────────────────────────────────

async def test_an_approved_scan_report_is_done():
    task = await _finish(_task(report=True), REPORT)
    assert task.status is TaskStatus.DONE
    assert task.verification.passed and any("report" in c.lower() for c in task.verification.checked)


@pytest.mark.parametrize("task", [_task(), _task(report=True, source="manual")], ids=["no tag", "not scheduled"])
async def test_only_a_scheduled_report_task_may_finish_without_changes(task):
    assert (await _finish(task, REPORT)).status is TaskStatus.IN_REVIEW


_STEP = REPORT["steps"][0]


@pytest.mark.parametrize("raw", [
    _with(REPORT, judge={**APPROVED, "verdict": "REJECTED"}),
    _with(REPORT, judge={}),
    _with(REPORT, steps=[]),
    _with(REPORT, steps=[_STEP, {**_STEP, "status": "failed"}]),
    _with(REPORT, steps=[{**_STEP, "observations": []}]),
    _with(REPORT, steps=[{**_STEP, "changed_files": ["a.py"]}]),
    _with(REPORT, steps=[{**_STEP, "deleted_files": ["a.py"]}]),
    _with(REPORT, steps=[{**_STEP, "moved_files": ["a.py"]}]),
    _with(REPORT, commits=["abc123"]),
    _with(REPORT, plan={"goal": "scan", "steps": [{"id": 1, "type": "edit", "description": "write"}]}),
], ids=["rejected", "no verdict", "no step", "a failed step", "no findings", "changed", "deleted", "moved",
        "committed", "planned an edit"])
def test_a_report_that_is_not_an_approved_look_does_not_pass(raw):
    verdict = verification_from_run(raw, report_only=True)
    assert verdict is None or not verdict.passed


def test_the_scans_and_the_health_check_are_marked_as_reports():
    assert [s["name_suffix"] for s in COMPANY_SCHEDULES if not s.get("reports_only")] == ["seo-geo-aeo-aio-audit"]
    assert is_report_task(_task(report=True)) and not is_report_task(_task())


# ── changed files ────────────────────────────────────────────────────────────

async def test_tested_and_approved_code_without_a_pull_request_is_not_done():
    task = await _finish(_task(), CODE)
    assert task.status is TaskStatus.IN_REVIEW and task.verification is None
    assert any("in no pull request" in e.message for e in task.execution_log)


async def test_the_same_code_in_a_pull_request_is_done():
    assert (await _finish(_task(), _with(CODE, pr_url=PR))).status is TaskStatus.DONE


@pytest.mark.parametrize("url", ["", "yes", "https://github.com/acme/app", "https://evil.test/acme/app/pull/7"])
def test_only_a_pull_request_link_counts(url):
    task = _task()
    settle_success(task, _with(CODE, pr_url=url), actor="runtime:internal_agent")
    assert task.status is TaskStatus.IN_REVIEW


async def test_a_report_task_that_changed_code_needs_a_pull_request_too():
    assert (await _finish(_task(report=True), CODE)).status is TaskStatus.IN_REVIEW


async def test_a_rejected_change_still_goes_back_for_rework():
    task = await _finish(_task(), _with(CODE, judge={**APPROVED, "verdict": "REJECTED"}))
    assert task.status is TaskStatus.IN_PROGRESS and task.pending_agent_run


async def test_the_review_autopilot_does_not_complete_undelivered_code(monkeypatch):
    async def _never(*args, **kwargs):
        raise AssertionError("there is no pull request to check")

    monkeypatch.setattr(independent_verifier, "verify", _never)
    task = await _finish(_task(), CODE)
    store = TaskStore()
    await store.create(task)
    await run_review_autopilot(store)
    assert (await store.get(task.task_id)).status is not TaskStatus.DONE


def test_a_person_may_still_accept_undelivered_work():
    from tasks.service import TaskWorkflowService

    task = _task()
    settle_success(task, CODE, actor="runtime:internal_agent")
    TaskWorkflowService(store=TaskStore()).transition(task, TaskStatus.DONE, actor="owner@x.test")
    assert task.status is TaskStatus.DONE


async def test_a_high_risk_change_without_a_pull_request_stays_with_a_person(monkeypatch):
    import tasks.service as ts
    import tasks.verification as tv

    for module in (ts, tv):
        monkeypatch.setattr(module, "approval_reason", lambda raw: "High-risk change verified")
    task = await _finish(_task(), CODE)
    assert task.status is TaskStatus.IN_REVIEW and tv.HIGH_RISK_TAG in task.tags
    assert any("in no pull request" in e.message for e in task.execution_log)


def test_the_note_says_what_is_missing():
    assert "in no pull request" in task_verdict(_task(), CODE)[1]
    assert task_verdict(_task(), _with(CODE, pr_url=PR))[1] is None


# ── the mark reaches the task ────────────────────────────────────────────────

def test_a_directive_keeps_its_report_mark(monkeypatch):
    import packages.scheduler.scheduler as sched

    seen = {}

    class _Scheduler:
        def create(self, **kw):
            seen.update(kw)
            raise RuntimeError("stop here")

    monkeypatch.setattr(sched, "get_scheduler", lambda: _Scheduler())
    agency = Agency.__new__(Agency)
    from agent.agency import AgentRole

    directive = agency._make_directive(role=AgentRole.SCOUT, title="Health: Acme", instruction="look", priority=5)
    directive.tags = ["company:co_x", REPORT_ONLY_TAG]
    agency._dispatch_directive(directive)
    assert {"company:co_x", REPORT_ONLY_TAG} <= set(seen["tags"])
