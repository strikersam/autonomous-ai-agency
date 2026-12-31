"""The agency closes its own pull requests that nothing will ever merge (tasks/pr_cleanup.py)."""
from __future__ import annotations

import time

import pytest

from tasks import pr_cleanup
from tasks.models import Task, TaskComment, TaskStatus
from tasks.store import TaskStore

DAY = 24 * 3600
LINE = "**PR:** https://github.com/acme/shop/pull/{}"


def _pr(number: int, **extra) -> dict:
    repo = {"full_name": "acme/shop"}
    return {"number": number, "state": "open", "draft": False, "created_at": "2099-01-01T00:00:00Z", "labels": [],
            "head": {"ref": f"agent/task-{number}", "sha": f"sha{number}", "repo": repo},
            "base": {"ref": "master", "repo": repo}, **extra}


class FakeGitHub:
    repo = "acme/shop"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict]] = []
        self.merged: set[int] = set()
        self.made = "2099-01-01T00:00:00Z"
        self.checks = {"sha7": "success", "master-sha": "success"}

    async def call(self, method, path, *, params=None, json=None):
        if method != "GET":
            self.sent.append((method, path, json))
            return {}
        if path.startswith("/pulls/"):
            return {"merged_at": "2099-01-02T00:00:00Z" if int(path.rsplit("/", 1)[1]) in self.merged else None}
        if path == "/branches/master":
            return {"protection": {"required_status_checks": {"contexts": ["Test"]}}}
        if path.endswith("/check-runs"):
            return {"check_runs": [{"id": 1, "name": "Test", "status": "completed",
                                    "conclusion": self.checks[path.split("/")[2]]}]}
        return {"sha": "master-sha", "commit": {"committer": {"date": self.made}}}

    @property
    def closed(self) -> list[str]:
        return [path for method, path, _ in self.sent if method == "PATCH"]


async def _close(status: TaskStatus, *, gh=None, opened=None, lines=(7,), idle: float = 2 * DAY, **task):
    store, gh = TaskStore(), gh or FakeGitHub()
    comments = [TaskComment(author="dev", body=LINE.format(n)) for n in lines]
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
        assert gh.sent[0][1] == "/issues/7/comments" and "can be reopened" in gh.sent[0][2]["body"]
        assert "verdict" not in gh.sent[0][2]["body"].lower()  # the merge gate reads comments


@pytest.mark.parametrize("newer_open, newer_merged, closed", [(True, False, True), (False, True, True), (False, False, False)])
async def test_a_newer_pull_request_of_the_same_task_replaces_the_older(newer_open, newer_merged, closed):
    gh = FakeGitHub()
    gh.merged = {9} if newer_merged else set()
    done, gh = await _close(TaskStatus.DONE, gh=gh, lines=(7, 9), opened=[_pr(7)] + ([_pr(9)] if newer_open else []))
    assert gh.closed == (["/pulls/7"] if closed else [])
    assert not closed or "#9" in done


@pytest.mark.parametrize("on_pr, on_master, made, closed", [
    ("failure", "success", "2001-01-01T00:00:00Z", True),
    ("failure", "failure", "2001-01-01T00:00:00Z", False),  # master is red: not this change's fault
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


async def test_a_task_that_only_mentions_a_pull_request_does_not_close_it():
    store, gh = TaskStore(), FakeGitHub()
    await store.create(Task(owner_id="system", title="T", status=TaskStatus.WONT_DO,
                            result="See https://github.com/acme/shop/pull/7 and PR: https://github.com/other/x/pull/7"))
    assert await pr_cleanup.close_one(gh, store, [_pr(7)]) is None and gh.sent == []


def test_the_pattern_reads_what_a_run_reports():
    from agent.loop import AgentRunner

    url = "https://github.com/acme/shop/pull/7"
    runner = AgentRunner.__new__(AgentRunner)
    for text in (runner._build_summary("g", [], [], url), runner._build_report("g", [], [], url)):
        assert pr_cleanup._opened_by(Task(owner_id="s", title="T", result=text), "acme/shop") == {7}
