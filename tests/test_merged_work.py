"""A task whose own pull request was merged is done and does not run again (tasks/merged_work.py)."""
from __future__ import annotations

import time

import pytest

from agent.loop import AgentRunner
from agent.pr_gate import render_pr_body
from tasks import merged_work, pr_upkeep
from tasks.models import Task, TaskComment, TaskStatus
from tasks.service import TaskWorkflowService
from tasks.store import TaskStore

HEAD, OTHER = "a" * 40, "b" * 40
GOAL = "Write the backlog schema"
MERGED = "2026-12-31T00:02:15Z"


def _said(body: str, login: str = "acme") -> dict:
    return {"user": {"login": login}, "body": body}


class FakeGitHub:
    repo = "acme/shop"

    def __init__(self, *comments: dict, merged: str | None = MERGED, goal: str = GOAL) -> None:
        self.comments = list(comments) or [_said(f"Looks right.\n\nVerdict: PASS+NOTES {HEAD}")]
        self.pr = {"number": 7, "state": "closed", "merged_at": merged, "body": render_pr_body(goal, None, None, None, []),
                   "head": {"ref": "agent/task-1", "sha": HEAD}, "base": {"ref": "master"}}

    async def call(self, method, path, **kwargs):
        assert (method, path) == ("GET", "/pulls/7")
        return self.pr

    async def pages(self, path, **params):
        return [] if path == "/pulls" else self.comments


async def _settle(gh=None, *, status=TaskStatus.TODO, pending=True, extra=(), **fields) -> Task:
    store = TaskStore()
    report = AgentRunner.__new__(AgentRunner)._build_report(GOAL, [], ["c1"], "https://github.com/acme/shop/pull/7")
    task = Task(owner_id="system", title="T", status=status, pending_agent_run=pending, error_message="old",
                comments=[TaskComment(author="agent:dev", body=report, created_at=1.0), *extra], **fields)
    await store.create(task)
    await merged_work.settle_one(gh or FakeGitHub(), store, TaskWorkflowService(store=store))
    return await store.get(task.task_id)


@pytest.mark.parametrize("status, fields", [
    (TaskStatus.TODO, {}), (TaskStatus.IN_PROGRESS, {}), (TaskStatus.FAILED, {"pending": False}),
    (TaskStatus.BLOCKED, {"pending": False, "blocked_reason": "x"}),
    (TaskStatus.IN_REVIEW, {"pending": False, "review_reason": "x"})])
async def test_an_open_task_with_a_merged_pull_request_is_done(status, fields):
    task = await _settle(status=status, **fields)
    assert task.status is TaskStatus.DONE and not task.pending_agent_run
    assert task.verification.verdict == "PASS+NOTES" and "pull/7" in task.verification.evidence[0]
    assert task.error_message is None and task.completed_at


@pytest.mark.parametrize("comments", [
    [_said(f"Verified-head: {HEAD}\nVerdict: PASS")],
    [_said("Verdict: FAIL"), _said(f"**Verdict:** PASS {HEAD}")]])
async def test_every_form_the_merge_gate_accepts_counts(comments):
    assert (await _settle(FakeGitHub(*comments))).status is TaskStatus.DONE


@pytest.mark.parametrize("gh", [
    FakeGitHub(merged=None),
    FakeGitHub(goal="Something else"),
    FakeGitHub(_said("Merged by hand")),
    FakeGitHub(_said(f"Verdict: PASS {OTHER}")),
    FakeGitHub(_said(f"Verdict: PASS {HEAD}"), _said(f"Verdict: FAIL {HEAD}")),
    FakeGitHub(_said(f"Verdict: PASS {HEAD}", login="stranger"))])
async def test_without_proof_the_task_stays_open(gh):
    assert (await _settle(gh)).status is TaskStatus.TODO


async def test_a_person_who_asks_for_more_after_the_merge_gets_it():
    later = TaskComment(author="me@example.com", body="Also add a field", created_at=time.time() + 9e8)
    assert (await _settle(extra=[later])).status is TaskStatus.TODO


async def test_a_running_task_and_one_that_waits_for_approval_are_left_alone():
    assert (await _settle(status=TaskStatus.IN_PROGRESS, pending=False)).status is TaskStatus.IN_PROGRESS
    assert (await _settle(requires_approval=True)).status is TaskStatus.TODO


async def test_the_upkeep_pass_runs_it_with_no_pull_request_open(monkeypatch):
    seen = []

    async def settle(gh, store, workflow):
        seen.append(gh)
        return "settled"

    monkeypatch.setattr(pr_upkeep, "may_merge_now", lambda: True)
    monkeypatch.setattr(merged_work, "settle_one", settle)
    gh = FakeGitHub()
    assert await pr_upkeep.keep_mergeable(TaskStore(), None, gh) == "settled" and seen == [gh]
