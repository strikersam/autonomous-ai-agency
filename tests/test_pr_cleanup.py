"""The agency closes its own pull requests that nothing will ever merge (tasks/pr_cleanup.py)."""
from __future__ import annotations

import time

import httpx
import pytest

from agent.loop import AgentRunner
from agent.pr_gate import render_pr_body
from tasks import pr_cleanup
from tasks.models import Task, TaskComment, TaskStatus
from tasks.store import TaskStore

DAY = 24 * 3600
GOAL = "Fix the cart"
URL = "https://github.com/acme/shop/pull/{}"
CLOSED = {"body": "Closed by the agency: its task failed. The branch is kept."}


def _report(number: int, goal: str = GOAL) -> str:
    """What a real run writes on its task."""
    return AgentRunner.__new__(AgentRunner)._build_report(goal, [], ["c1"], URL.format(number))


def _pr(number: int, *, goal: str = GOAL, **extra) -> dict:
    repo = {"full_name": "acme/shop"}
    return {"body": render_pr_body(goal, None, None, None, []), "number": number, "state": "open", "draft": False, "created_at": "2099-01-01T00:00:00Z", "labels": [],
            "head": {"ref": f"agent/task-{number}", "sha": f"sha{number}", "repo": repo},
            "base": {"ref": "master", "repo": repo}, **extra}


class FakeGitHub:
    repo = "acme/shop"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict]] = []
        self.others: dict[int, dict] = {}
        self.comments: list[dict] = []
        self.fails = ""
        self.made = "2099-01-01T00:00:00Z"
        self.checks = {"sha7": "success", "master-sha": "success"}

    async def pages(self, path, **params):
        return self.comments

    async def call(self, method, path, *, params=None, json=None):
        if method != "GET":
            if self.fails == method:
                raise httpx.ConnectError("down")
            self.sent.append((method, path, json))
            return {}
        if path.startswith("/pulls/"):
            return self.others[int(path.rsplit("/", 1)[1])]
        if path == "/branches/master":
            return {"protection": {"required_status_checks": {"contexts": ["Test", "Only on pull requests"]}}}
        if path.endswith("/check-runs"):
            if not self.checks[path.split("/")[2]]:
                return {"check_runs": []}
            return {"check_runs": [{"id": 1, "name": "Test", "status": "completed",
                                    "conclusion": self.checks[path.split("/")[2]]}]
                    + ([{"id": 2, "name": "Only on pull requests", "status": "completed", "conclusion": "success"}]
                       if "sha7" in path else [])}
        return {"sha": "master-sha", "commit": {"committer": {"date": self.made}}}

    @property
    def closed(self) -> list[str]:
        return [path for method, path, _ in self.sent if method == "PATCH"]


async def _close(status: TaskStatus, *, gh=None, opened=None, lines=(7,), idle: float = 2 * DAY, **task):
    store, gh = TaskStore(), gh or FakeGitHub()
    comments = [TaskComment(author="dev", body=_report(n)) for n in lines]
    await store.create(Task(owner_id="system", title="T", status=status, comments=comments, **task))
    for doc in store._mem.values():
        doc["updated_at"] = time.time() - idle
    return await pr_cleanup.close_one(gh, store, opened or [_pr(7)]), gh


@pytest.mark.parametrize("status, idle, closed", [
    (TaskStatus.WONT_DO, 0, True),
    (TaskStatus.FAILED, 2 * DAY, True),
    (TaskStatus.FAILED, 3600, False),  # may be retried
    (TaskStatus.DONE, 2 * DAY, False),
    (TaskStatus.IN_PROGRESS, 2 * DAY, False),
    (TaskStatus.IN_REVIEW, 2 * DAY, False),
])
async def test_only_a_given_up_task_closes_its_pull_request(status, idle, closed):
    done, gh = await _close(status, idle=idle)
    assert bool(done) is closed
    assert gh.closed == (["/pulls/7"] if closed else [])
    if closed:
        assert gh.sent[1][1] == "/issues/7/comments" and "Reopen it" in gh.sent[1][2]["body"]
        assert "verdict" not in gh.sent[1][2]["body"].lower()  # the merge gate reads comments


@pytest.mark.parametrize("newer, closed", [
    (_pr(9), True),
    (_pr(9, state="closed", merged_at="2099-01-02T00:00:00Z"), True),
    (_pr(9, state="closed"), False),
    (_pr(9, goal="Something else"), False),
])
async def test_a_newer_pull_request_of_the_same_task_replaces_the_older(newer, closed):
    gh = FakeGitHub()
    gh.others[9] = newer
    done, gh = await _close(TaskStatus.DONE, gh=gh, lines=(7, 9))
    assert gh.closed == (["/pulls/7"] if closed else [])
    assert not closed or "#9" in done


async def test_a_failed_close_leaves_no_comment_behind():
    gh = FakeGitHub()
    gh.fails = "PATCH"
    done, gh = await _close(TaskStatus.WONT_DO, gh=gh)
    assert done is None and gh.sent == []  # so the next pass tries again


async def test_one_that_somebody_reopened_stays_open():
    gh = FakeGitHub()
    gh.comments = [CLOSED]
    done, gh = await _close(TaskStatus.WONT_DO, gh=gh)
    assert done is None and gh.sent == []


@pytest.mark.parametrize("on_pr, on_master, made, closed", [
    ("failure", "success", "2001-01-01T00:00:00Z", True),
    ("failure", "failure", "2001-01-01T00:00:00Z", False),  # master is red: not this change's fault
    ("failure", "", "2001-01-01T00:00:00Z", False),  # nothing ran on master: nobody knows
    ("failure", "success", "2099-01-01T00:00:00Z", False),  # the repair workflows still have time
    ("success", "success", "2001-01-01T00:00:00Z", False),
])
async def test_a_finished_pull_request_that_stays_red_is_closed(on_pr, on_master, made, closed):
    gh = FakeGitHub()
    gh.checks, gh.made = {"sha7": on_pr, "master-sha": on_master}, made
    done, _ = await _close(TaskStatus.DONE, gh=gh)
    assert bool(done) is closed


@pytest.mark.parametrize("pr", [
    _pr(7, labels=[{"name": "needs-human"}]),
    _pr(7, created_at="2001-01-01T00:00:00Z"),  # older than the task: only mentioned by it
    _pr(7, head={"ref": "fix/by-a-person", "sha": "sha7", "repo": {"full_name": "acme/shop"}}),
    _pr(7, head={"ref": "agent/task-7", "sha": "sha7", "repo": {"full_name": "stranger/shop"}}),
])
async def test_other_pull_requests_stay_open(pr):
    done, gh = await _close(TaskStatus.WONT_DO, opened=[pr])
    assert done is None and gh.sent == []


@pytest.mark.parametrize("text", [
    f"Superseded by PR: {URL.format(7)}",
    f"**PR:** {URL.format(7)}",
    f"## Goal: Review **PR:** {URL.format(7)}\n**Applied steps:** 1/1",
    f"## Goal: Review\n**Applied steps:** 1/1\n\n### Findings\n> {GOAL}\n**PR:** {URL.format(7)}",
    _report(7, goal="Review the cart"),  # the pull request states another goal
    _report(7).replace("acme/shop", "other/shop"),
])
@pytest.mark.parametrize("status", [TaskStatus.WONT_DO, TaskStatus.FAILED])
async def test_a_task_that_only_mentions_a_pull_request_does_not_close_it(text, status):
    store, gh = TaskStore(), FakeGitHub()
    task = Task(owner_id="system", title="T", status=status, result=text,
                comments=[TaskComment(author="owner@example.com", body=text)])
    await store.create(task)
    store._mem[task.task_id]["updated_at"] = time.time() - 9 * DAY
    assert await pr_cleanup.close_one(gh, store, [_pr(7)]) is None and gh.sent == []


async def test_a_comment_naming_a_newer_pull_request_does_not_replace_a_verified_one():
    store, gh = TaskStore(), FakeGitHub()
    gh.others[9] = _pr(9)
    await store.create(Task(owner_id="system", title="T", status=TaskStatus.DONE, result=_report(7),
                            comments=[TaskComment(author="dev", body=f"Not the related PR: {URL.format(9)}")]))
    assert await pr_cleanup.close_one(gh, store, [_pr(7)]) is None and gh.sent == []


def test_a_goal_of_several_lines_is_recognised():
    goal = "Fix the cart\n\nand its tests"
    task = Task(owner_id="s", title="T", result=_report(7, goal))
    assert pr_cleanup._is_its_own(_pr(7, goal=goal), pr_cleanup._opened_by(task, "acme/shop")[7])
