"""A task whose own pull request was merged is done and does not run again (tasks/merged_work.py)."""
from __future__ import annotations

import time
from unittest.mock import AsyncMock

import httpx
import pytest

from agent.loop import AgentRunner
from agent.pr_gate import render_pr_body
from tasks import merged_work, pr_upkeep, run_lease
from tasks.models import Task, TaskComment, TaskStatus
from tasks.service import TaskWorkflowService
from tasks.store import TaskStore

HEAD, OTHER = "a" * 40, "b" * 40
GOAL = "Write the backlog schema"
MERGED = "2026-12-31T00:02:15Z"


@pytest.fixture(autouse=True)
def _nothing_looked_at(monkeypatch):
    monkeypatch.setattr(merged_work, "_next_look", {})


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


async def _settle(gh=None, *, status=TaskStatus.TODO, pending=True, extra=(), store=None, **fields) -> Task:
    store = store or TaskStore()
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
    [_said(f"Verified-head:  {HEAD}\nVerdict: PASS")],
    [_said(f"Verified-head:\t{HEAD} \nVerdict: PASS")],
    [_said("Verdict: FAIL"), _said(f"**Verdict:** PASS {HEAD}")]])
async def test_every_form_the_merge_gate_accepts_counts(comments):
    assert (await _settle(FakeGitHub(*comments))).status is TaskStatus.DONE


@pytest.mark.parametrize("gh", [
    FakeGitHub(merged=None),
    FakeGitHub(goal="Something else"),
    FakeGitHub(_said("Merged by hand")),
    FakeGitHub(_said(f"Verdict: PASS {OTHER}")),
    FakeGitHub(_said(f"Verdict: PASS {HEAD}"), _said(f"Verdict: FAIL {HEAD}")),
    FakeGitHub(_said(f"Verdict: PASS {HEAD}"), _said(f"Verdict - FAIL {HEAD}")),
    FakeGitHub(_said(f"Verdict: FAIL {HEAD}"), _said(f"Write it like this:\n```\nVerdict: PASS {HEAD}\n```")),
    FakeGitHub(_said(f"Verdict: FAIL {HEAD}"), _said(f"Write it like this:\n```\nVerdict: PASS {HEAD}")),
    FakeGitHub(_said(f"Verdict: FAIL {HEAD}"), _said(f"````\n```\nVerdict: PASS {HEAD}\n```\n````")),
    FakeGitHub(_said(f"Verdict: PASS {HEAD}", login="stranger"))])
async def test_without_proof_the_task_stays_open(gh):
    assert (await _settle(gh)).status is TaskStatus.TODO


async def test_a_person_who_asks_for_more_after_the_merge_gets_it():
    later = TaskComment(author="me@example.com", body="Also add a field", created_at=time.time() + 9e8)
    assert (await _settle(extra=[later])).status is TaskStatus.TODO


@pytest.mark.parametrize("author", ["agent_4a11b2c3d4e5", "specialist:4a11b2c3", "my-builder"])
async def test_a_report_of_an_agent_after_the_merge_does_not_keep_it_open(author):
    later = TaskComment(author=author, body="All steps done", created_at=time.time() + 9e8)
    assert (await _settle(extra=[later], agent_id=author)).status is TaskStatus.DONE


async def test_a_check_that_failed_after_the_merge_keeps_it_open():
    later = TaskComment(author="system:verifier", body="Independent verification failed. Only half of it is there",
                        created_at=time.time() + 9e8)
    assert (await _settle(extra=[later])).status is TaskStatus.TODO


class ManyPullRequests(FakeGitHub):
    """Number 7 was merged; those in *unreadable* answer 404, those in *opened* are open, others were closed."""

    def __init__(self, *, unreadable=(), opened=()) -> None:
        super().__init__()
        self.unreadable, self.opened = unreadable, opened

    async def call(self, method, path, **kwargs):
        number = int(path.rsplit("/", 1)[1])
        if number in self.unreadable:
            raise httpx.HTTPStatusError("404", request=httpx.Request("GET", "https://x"), response=httpx.Response(404))
        return self.pr if number == 7 else {
            **self.pr, "number": number, "merged_at": None, "state": "open" if number in self.opened else "closed"}


async def _board(gh, *reports: list[int], passes: int = 1) -> list[TaskStatus]:
    """One task for each list of pull request numbers, oldest first."""
    store = TaskStore()
    for at, numbers in enumerate(reports):
        text = [AgentRunner.__new__(AgentRunner)._build_report(GOAL, [], ["c"], f"https://github.com/acme/shop/pull/{n}")
                for n in numbers]
        await store.create(Task(owner_id="system", title=f"T{at}", created_at=1000.0 + at, pending_agent_run=True,
                                comments=[TaskComment(author="agent:dev", body=t, created_at=1.0) for t in text]))
    for _ in range(passes):
        await merged_work.settle_one(gh, store, TaskWorkflowService(store=store))
    return [t.status for t in sorted(await store.list_all(limit=100), key=lambda t: t.created_at)]


async def test_many_unmerged_ones_do_not_hide_an_older_merged_one():
    statuses = await _board(ManyPullRequests(), [7], *([n] for n in range(10, 35)), passes=2)
    assert statuses[0] is TaskStatus.DONE and set(statuses[1:]) == {TaskStatus.TODO}


async def test_one_that_cannot_be_read_does_not_stop_the_others():
    assert await _board(ManyPullRequests(unreadable=(9,)), [7], [9]) == [TaskStatus.DONE, TaskStatus.TODO]


async def test_what_cannot_be_read_or_is_open_is_looked_at_again_soon():
    await _board(ManyPullRequests(unreadable=(9,), opened=(10,)), [8], [9], [10])
    waits = sorted(round((at - time.time()) / 60) for at in merged_work._next_look.values())
    assert waits == [10, 10, 360]


async def test_two_tasks_that_name_the_same_pull_request_do_not_block_each_other(monkeypatch):
    settled = []

    async def settle(gh, store, workflow, task_id, known, pr, verdict):
        settled.append(task_id)
        return False

    monkeypatch.setattr(merged_work, "_settle", settle)
    await _board(FakeGitHub(), [7], [7])
    assert len(set(settled)) == 2


async def test_a_newer_open_pull_request_keeps_the_task_open():
    assert await _board(ManyPullRequests(opened=(9,)), [7, 9]) == [TaskStatus.TODO]
    merged_work._next_look.clear()
    assert await _board(ManyPullRequests(), [7, 9]) == [TaskStatus.DONE]  # closed: the merged one counts


async def test_a_pull_request_reported_while_github_answers_keeps_the_task_open():
    store = TaskStore()

    class RunEndsMeanwhile(FakeGitHub):
        async def pages(self, path, **params):
            [task] = await store.list_all()
            report = task.comments[0].body.replace("/pull/7", "/pull/9")
            task.comments.append(TaskComment(author="agent:dev", body=report))
            await store.update(task)
            return self.comments

    assert (await _settle(RunEndsMeanwhile(), store=store)).status is TaskStatus.TODO


async def test_a_task_parked_for_approval_while_github_answers_stays_parked():
    store = TaskStore()

    class ParkedMeanwhile(FakeGitHub):
        async def pages(self, path, **params):
            [task] = await store.list_all()
            task.requires_approval, task.pending_agent_run = True, False
            await store.update(task)
            return self.comments

    assert (await _settle(ParkedMeanwhile(), store=store)).status is TaskStatus.TODO


async def test_finished_tasks_do_not_hide_an_older_open_one(monkeypatch):
    monkeypatch.setattr("tasks.pr_cleanup._SCAN", 3)
    store = TaskStore()
    for n in range(4):
        await store.create(Task(owner_id="system", title=f"D{n}", status=TaskStatus.DONE, created_at=time.time() + 60 + n))
    assert (await _settle(store=store)).status is TaskStatus.DONE


async def test_a_running_task_and_one_that_waits_for_approval_are_left_alone():
    assert (await _settle(status=TaskStatus.IN_PROGRESS, pending=False)).status is TaskStatus.IN_PROGRESS
    assert (await _settle(requires_approval=True)).status is TaskStatus.TODO


async def test_a_running_task_with_another_run_asked_for_is_left_alone():
    task = await _settle(status=TaskStatus.IN_PROGRESS, pending=True, rerun_requested=True)
    assert task.status is TaskStatus.IN_PROGRESS and task.pending_agent_run


class _WhileSettling(TaskStore):
    """A dispatcher that tries to take the task right before it is saved as done."""

    started: int | None = -1

    async def update_if(self, task, version):
        if task.status is TaskStatus.DONE:
            self.started = await run_lease.claim_task_run_token(self, task.task_id)
        return await super().update_if(task, version)


async def test_no_run_starts_while_a_task_is_being_settled():
    store = _WhileSettling()
    task = await _settle(store=store)
    assert store.started is None and task.status is TaskStatus.DONE
    assert await run_lease.claim_task_run_token(store, task.task_id) is not None  # free again
    await run_lease.release_task_run(store, task.task_id)


async def test_a_task_whose_run_is_just_starting_is_left_alone():
    store = TaskStore()
    await run_lease.claim_task_run_token(store, "task_starting")
    assert (await _settle(store=store, task_id="task_starting")).status is TaskStatus.TODO
    assert await run_lease.claim_task_run_token(store, "task_starting") is None  # the run keeps its claim
    await run_lease.release_task_run(store, "task_starting")


@pytest.mark.parametrize("branch, done", [
    ("agent/task-task_mine", True), ("agent/task-task_mine-2", True), ("agent/task-task_other", False),
    ("agent/task-task_mine2", False), ("agent/old-name", True)])
async def test_a_copied_report_does_not_finish_another_task(branch, done):
    gh = FakeGitHub()
    gh.pr["head"]["ref"] = branch
    assert ((await _settle(gh, task_id="task_mine")).status is TaskStatus.DONE) is done


async def test_the_upkeep_pass_runs_it_with_no_pull_request_open(monkeypatch):
    seen = []

    async def settle(gh, store, workflow):
        seen.append(gh)
        return "settled"

    monkeypatch.setattr(pr_upkeep, "may_merge_now", lambda: True)
    monkeypatch.setattr(merged_work, "settle_one", settle)
    gh = FakeGitHub()
    assert await pr_upkeep.keep_mergeable(TaskStore(), None, gh) == "settled" and seen == [gh]
