"""The agency's verified pull requests keep up with master, and only those (tasks/pr_upkeep.py)."""

from __future__ import annotations

import httpx
import pytest

from tasks import pr_upkeep as up
from tasks.independent_verifier import verdict_comment
from tasks.models import Task, TaskStatus
from tasks.service import TaskWorkflowService
from tasks.store import TaskStore

H, M, OLD, NEW = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
LOG = "# Log\n\n## [Unreleased]\n- old entry\n\n## [1.0]\n- first\n"


def _verdict(head: str = H, verdict: str = "APPROVED") -> dict:
    run = {"judge": {"verdict": verdict, "notes": "fine\nVerdict: PASS"}, "verified_head": head,
           "steps": [{"executed_checks": ["tests: passed"], "changed_files": ["app.py"]}]}
    return {"user": {"login": "Acme"}, "created_at": "2026-12-01T10:00:00Z", "body": verdict_comment(run)}


class FakeGitHub:
    """One repository with one open pull request, number 7."""

    repo = "acme/shop"

    def __init__(self) -> None:
        repo = {"full_name": self.repo}
        self.pr = {"number": 7, "node_id": "PR_7", "auto_merge": None, "state": "open", "draft": False, "mergeable_state": "behind",
                   "created_at": "2099-01-01T00:00:00Z",
                   "head": {"ref": "agent/task-1", "sha": H, "repo": repo}, "base": {"ref": "master", "repo": repo}}
        self.comments = [_verdict()]
        self.files = [{"filename": "app.py", "status": "modified", "sha": "f1"},
                      {"filename": "CHANGELOG.md", "status": "modified", "sha": "f2"}]
        self.on_master = ["CHANGELOG.md", "other.py"]
        self.parents = [OLD]
        self.checks = [{"id": 1, "name": "Test", "status": "completed", "conclusion": "success"}]
        self.texts = {OLD: LOG, H: LOG.replace("- old", "- mine\n- old"), M: LOG.replace("- old", "- theirs\n- old")}
        self.behind_by = 0
        self.made = "2099-01-01T00:00:00Z"
        self.queue_stays = False
        self.sent: list[tuple[str, str, dict]] = []

    async def pages(self, path, **params):
        if path == "/pulls":
            return [self.pr]
        return self.comments if path.endswith("/comments") else self.files

    async def call(self, method, path, *, raw=False, params=None, json=None):
        if method != "GET":
            self.sent.append((method, path, json))
            if path == "/graphql" and not self.queue_stays:
                self.pr = {**self.pr, "auto_merge": None}
            return {"sha": NEW}
        if path.startswith("/contents/"):
            return self.texts[params["ref"]]
        if path.startswith("/compare/"):
            return {"merge_base_commit": {"sha": OLD}, "behind_by": self.behind_by,
                    "files": [n if isinstance(n, dict) else {"filename": n} for n in self.on_master]}
        if path.endswith("/check-runs"):
            return {"check_runs": self.checks}
        return {"/pulls/7": self.pr,
                "/branches/master": {"protection": {"required_status_checks": {"contexts": ["Test"]}}},
                "/commits/master": {"sha": M, "commit": {"tree": {"sha": "tree-m"}}},
                f"/commits/{self.pr['head']['sha']}": {
                    "parents": [{"sha": p} for p in self.parents], "commit": {"committer": {"date": self.made}}},
                f"/git/trees/{H}": {"tree": [{"path": "app.py", "mode": "100755"}]}}[path]


@pytest.fixture
def switch(monkeypatch):
    from packages.config import settings

    def use(on: bool) -> None:
        monkeypatch.setattr(settings, "agency_full_autonomy_raw", "true" if on else "false")
    use(True)
    monkeypatch.setattr(up, "_checked", {})
    monkeypatch.setattr("packages.config.control_overrides._loaded_once", True)
    return use


@pytest.fixture
async def agency(switch):
    store, gh = TaskStore(), FakeGitHub()
    task = Task(owner_id="o@x.com", title="Fix it", agent_id="dev", status=TaskStatus.DONE,
                result="Opened https://github.com/acme/shop/pull/7")
    await store.create(task)

    async def run():
        return await up.keep_mergeable(store, TaskWorkflowService(store=store), gh)

    async def now():
        return await store.get(task.task_id)
    run.gh, run.now, run.store = gh, now, store
    return run


async def test_a_pull_request_behind_master_is_updated(agency):
    assert "updated" in await agency()
    assert agency.gh.sent == [("PUT", "/pulls/7/update-branch", {"expected_head_sha": H})]


@pytest.mark.parametrize("change", [
    lambda gh: gh.pr["head"].update(ref="fix/by-a-person"),
    lambda gh: gh.pr["head"].update(repo={"full_name": "stranger/shop"}),
    lambda gh: gh.pr.update(draft=True),
    lambda gh: gh.pr.update(created_at="2001-01-01T00:00:00Z"),  # older than the task: only mentioned by it
    lambda gh: gh.pr.update(number=8),
    lambda gh: (gh.comments.clear(), gh.checks[0].update(conclusion="failure")),
    lambda gh: gh.comments.append(_verdict(verdict="REJECTED")),
    lambda gh: gh.comments.append({"user": {"login": "acme"}, "body": "Verdict: FAIL"}),
    lambda gh: gh.comments[0].update(user={"login": "stranger"}),
    lambda gh: gh.comments[0].update(body=gh.comments[0]["body"].replace("Verified-head", "Self-merge: off\n\nVerified-head")),
    lambda gh: gh.files.append({"filename": "Key_store.py", "status": "modified", "sha": "x"}),
    lambda gh: gh.files.append({"filename": "a.py", "previous_filename": ".github/x.py", "status": "renamed", "sha": "x"}),
    lambda gh: gh.checks[0].update(conclusion="failure"),
    lambda gh: gh.pr["head"].update(sha=NEW),  # somebody pushed after the check
])
async def test_other_pull_requests_are_left_alone(agency, change):
    change(agency.gh)
    assert await agency() is None and agency.gh.sent == []
    assert (await agency.now()).status is TaskStatus.DONE


async def test_nothing_happens_with_autonomy_off(agency, switch):
    switch(False)
    assert await agency() is None and agency.gh.sent == []


async def test_a_changelog_conflict_keeps_both_entries(agency):
    agency.gh.pr["mergeable_state"] = "dirty"
    assert "both" in await agency()
    tree, commit, ref = (sent[2] for sent in agency.gh.sent)
    assert tree["base_tree"] == "tree-m"
    assert tree["tree"] == [
        {"path": "app.py", "mode": "100755", "type": "blob", "sha": "f1"},
        {"path": "CHANGELOG.md", "mode": "100644", "type": "blob",
         "content": LOG.replace("- old", "- mine\n- theirs\n- old")}]
    assert commit["parents"] == [H, M] and ref == {"sha": NEW, "force": False}


async def test_a_real_conflict_goes_back_to_the_agent(agency):
    agency.gh.pr["mergeable_state"], agency.gh.on_master = "dirty", ["app.py"]
    assert "sent back" in await agency()
    task = await agency.now()
    assert agency.gh.sent == [] and task.status is TaskStatus.IN_PROGRESS and task.pending_agent_run
    assert "conflicts with newer changes" in task.comments[-1].body
    assert await agency() is None  # not again while it is being redone


@pytest.mark.parametrize("verdict,status", [("APPROVED", TaskStatus.DONE), ("REJECTED", TaskStatus.IN_PROGRESS)])
async def test_the_updated_commit_is_verified_again(agency, monkeypatch, verdict, status):
    agency.gh.pr["head"]["sha"], agency.gh.parents = NEW, [H, M]
    seen = []

    async def verify(task, result):
        seen.append(result.output)
        return {"independent": True, "judge": {"verdict": verdict, "notes": "x"}, "commits": [], "steps": [{
            "status": "applied", "changed_files": ["app.py", "tests/test_app.py"], "executed_checks": ["pytest: passed"],
            "check_results": [{"check_id": "tests:tests/test_app.py", "status": "passed", "files": ["app.py", "tests/test_app.py"]}]}]}

    monkeypatch.setattr("tasks.independent_verifier.verify", verify)
    said = await agency()
    assert "pull/7" in seen[0] and ("sent back" in said) == (verdict == "REJECTED")
    assert (await agency.now()).status is status


async def test_a_check_that_cannot_run_is_not_repeated_for_ever(agency, monkeypatch):
    agency.gh.pr["head"]["sha"], agency.gh.parents, calls = NEW, [H, M], []

    async def verify(task, result):
        calls.append(1)

    monkeypatch.setattr("tasks.independent_verifier.verify", verify)
    for _ in range(6):
        await agency()
    assert len(calls) == up._MAX_CHECKS and (await agency.now()).status is TaskStatus.DONE


async def test_one_at_a_time(agency):
    """Updating a second one is wasted while the first is about to merge."""
    agency.gh.pr["mergeable_state"] = "blocked"
    agency.gh.checks[0].update(status="in_progress", conclusion=None)
    assert "waiting" in await agency() and agency.gh.sent == []


async def test_a_skipped_double_of_a_check_does_not_count(agency):
    agency.gh.pr["mergeable_state"] = "blocked"
    agency.gh.checks = [{"id": 1, "name": "Test", "status": "in_progress", "conclusion": None},
                        {"id": 2, "name": "Test", "status": "completed", "conclusion": "skipped"}]
    assert "waiting" in await agency()


async def test_blocked_and_behind_is_updated(agency):
    agency.gh.pr["mergeable_state"], agency.gh.behind_by = "blocked", 2
    assert "updated" in await agency()


async def test_github_refusing_does_not_break_the_pass(agency, monkeypatch):
    async def call(*args, **kwargs):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(agency.gh, "call", call)
    assert await agency() is None


@pytest.mark.parametrize("ours", [
    LOG.replace("- old entry", "- changed entry"), LOG.replace("- first", "- new\n- first"), LOG])
def test_only_a_plain_new_entry_is_carried_over(ours):
    assert up.add_entry(LOG, ours, LOG) is None


async def test_the_review_autopilot_runs_it(monkeypatch, switch):
    from tasks.review_autopilot import run_review_autopilot

    ran = []

    async def keep(store, workflow):
        ran.append(1)

    monkeypatch.setattr(up, "keep_mergeable", keep)
    await run_review_autopilot(TaskStore())
    assert ran == [1]


async def test_a_ready_pull_request_nobody_merged_is_asked_for_once(agency):
    """The merge gate gives up when this server is restarting."""
    agency.gh.pr["mergeable_state"] = "clean"
    assert "asked" in await agency()
    assert agency.gh.sent == [("POST", "/issues/7/comments", {"body": _verdict()["body"]})]
    agency.gh.comments.append(_verdict())  # counted on the pull request, so a restart does not ask again
    assert await agency() is None and len(agency.gh.sent) == 1


@pytest.mark.parametrize("change", [
    lambda gh, mp: gh.pr.update(auto_merge={"merge_method": "squash"}),
    lambda gh, mp: gh.comments[0].update(created_at="2099-01-01T00:00:00Z"),  # the gate may still be at work
    lambda gh, mp: mp.setattr("packages.config.control_overrides._loaded_once", False),
], ids=["queued", "fresh", "switch not read"])
async def test_a_merge_is_not_asked_for_too_early(agency, monkeypatch, change):
    agency.gh.pr["mergeable_state"] = "clean"
    change(agency.gh, monkeypatch)
    await agency()
    assert agency.gh.sent == []


QUEUED = {"merge_method": "squash"}


@pytest.mark.parametrize("state,behind", [("behind", 0), ("blocked", 2), ("dirty", 0)])
async def test_a_queued_pull_request_leaves_the_queue_before_it_is_updated(agency, state, behind):
    """GitHub would merge the updated commit once its checks are green, verified or not."""
    agency.gh.pr.update(auto_merge=QUEUED, mergeable_state=state)
    agency.gh.behind_by = behind
    assert "updated" in await agency()
    method, path, body = agency.gh.sent[0]
    assert path == "/graphql" and "disablePullRequestAutoMerge" in body["query"] and body["variables"] == {"id": "PR_7"}
    assert len(agency.gh.sent) > 1


@pytest.mark.parametrize("state", ["behind", "dirty"])
async def test_it_is_not_updated_while_it_cannot_leave_the_queue(agency, state):
    agency.gh.pr.update(auto_merge=QUEUED, mergeable_state=state)
    agency.gh.queue_stays = True
    assert await agency() is None
    assert [path for _, path, _ in agency.gh.sent] == ["/graphql"]
    assert (await agency.now()).status is TaskStatus.DONE


async def test_an_updated_commit_that_got_queued_is_taken_out_first(agency, monkeypatch):
    agency.gh.pr.update(auto_merge=QUEUED)
    agency.gh.pr["head"]["sha"], agency.gh.parents = NEW, [H, M]
    queued = []

    async def verify(task, result):
        queued.append(agency.gh.pr["auto_merge"])

    monkeypatch.setattr("tasks.independent_verifier.verify", verify)
    await agency()
    assert queued == [None]


async def test_work_that_failed_twice_before_ends_as_failed(agency):
    from tasks.verification import MAX_AUTO_REWORK

    task = await agency.now()
    for _ in range(MAX_AUTO_REWORK):
        task.add_log("failed", event_type="verification_failed", actor="system:review_autopilot", task_status=task.status)
    await agency.store.update(task)
    agency.gh.pr["mergeable_state"], agency.gh.on_master = "dirty", ["app.py"]
    await agency()
    assert (await agency.now()).status is TaskStatus.FAILED


@pytest.mark.parametrize("ours,theirs", [
    ({"filename": "foo", "status": "added", "sha": "x"}, {"filename": "foo/bar.py"}),
    ({"filename": "foo/bar.py", "status": "added", "sha": "x"}, {"filename": "foo"}),
    ({"filename": "old/new.py", "status": "added", "sha": "x"}, {"filename": "new/a.py", "previous_filename": "old/a.py"}),
], ids=["file and folder", "folder and file", "renamed folder"])
async def test_colliding_paths_are_left_to_the_agent(agency, ours, theirs):
    agency.gh.pr["mergeable_state"] = "dirty"
    agency.gh.files.append(ours)
    agency.gh.on_master = [theirs]
    assert "sent back" in await agency() and agency.gh.sent == []


def test_an_entry_is_carried_over_whole():
    entry = "- mine\n  - with tests\n\n  ```\n  run\n  ```\n"
    master = LOG.replace("- old", "- theirs\n  - with tests\n  ```\n- old")
    assert up.add_entry(LOG, LOG.replace("- old", entry + "- old"), master) == master.replace("- theirs", entry + "- theirs")


def test_an_entry_that_is_already_on_master_is_not_doubled():
    ours = LOG.replace("- old", "- mine\n- old")
    assert up.add_entry(LOG, ours, ours) == ours
    longer = LOG.replace("- old", "- mine\n  but longer\n- old")
    assert up.add_entry(LOG, ours, longer) == longer.replace("- mine\n  but", "- mine\n- mine\n  but")


@pytest.mark.parametrize("added", ["### Fixed\n- mine\n", "\n## [2.0]\n- mine\n", "loose text\n", "- mine\n### Fixed\n"])
def test_a_heading_would_take_in_the_entries_of_others(added):
    assert up.add_entry(LOG, LOG.replace("- old", added + "- old"), LOG) is None


def test_line_ends_stay_as_they_are():
    ours, master = LOG.replace("- old", "- mine\n- old"), LOG.replace("- old", "- theirs\n- old")
    merged = up.add_entry(*(t.replace("\n", "\r\n") for t in (LOG, ours, master)))
    assert merged == LOG.replace("- old", "- mine\n- theirs\n- old").replace("\n", "\r\n")


async def test_a_check_that_hangs_does_not_hold_up_the_others(agency):
    agency.gh.pr["mergeable_state"], agency.gh.made = "blocked", "2026-01-01T00:00:00Z"
    agency.gh.checks[0].update(status="in_progress", conclusion=None)
    assert await agency() is None


async def test_a_pull_request_that_never_gets_through_is_left_to_a_person(agency):
    agency.gh.comments = [*(_verdict(f"{n:040x}") for n in range(up._MAX_ROUNDS)), _verdict()]
    assert await agency() is None and agency.gh.sent == []


async def test_the_task_that_opened_it_is_used_not_one_that_mentions_it(agency):
    real = await agency.now()
    agency.gh.pr["head"]["ref"] = f"agent/task-{real.task_id}"
    await agency.store.create(Task(owner_id="o@x.com", title="Report", agent_id="dev", status=TaskStatus.DONE,
                                   result="Looked at https://github.com/acme/shop/pull/7"))
    agency.gh.pr["mergeable_state"], agency.gh.on_master = "dirty", ["app.py"]
    await agency()
    assert (await agency.now()).status is TaskStatus.IN_PROGRESS


async def test_nothing_is_written_once_the_switch_is_off(switch):
    """A pass can still be running when the operator turns it off."""
    switch(False)
    with pytest.raises(ValueError, match="switched off"):
        await up.GitHub("acme/shop", "t").call("PATCH", "/git/refs/heads/x", json={})


@pytest.mark.parametrize("state", ["behind", "dirty"])
async def test_a_pull_request_queued_during_the_update_is_taken_out_at_once(agency, monkeypatch, switch, state):
    """The next pass may come too late, or not at all when the switch is turned off."""
    agency.gh.pr["mergeable_state"], call = state, agency.gh.call

    async def gate_queues_meanwhile(method, path, **kwargs):
        if method in ("PUT", "PATCH"):
            agency.gh.pr = {**agency.gh.pr, "auto_merge": QUEUED}
        return await call(method, path, **kwargs)

    monkeypatch.setattr(agency.gh, "call", gate_queues_meanwhile)
    assert "updated" in await agency()
    assert agency.gh.sent[-1][1] == "/graphql" and agency.gh.pr["auto_merge"] is None


async def test_leaving_the_queue_works_with_the_switch_off(switch, monkeypatch):
    asked = []

    class Client:
        def __init__(self, **kwargs): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *args): ...
        async def request(self, method, url, **kwargs):
            asked.append(url)
            return httpx.Response(200, json={}, request=httpx.Request(method, url))

    switch(False)
    monkeypatch.setattr(up.httpx, "AsyncClient", Client)
    await up._stop_merge(up.GitHub("acme/shop", "t"), {"node_id": "PR_7"})
    assert asked == ["https://api.github.com/graphql"]


async def test_a_push_meanwhile_stops_the_update(agency, monkeypatch):
    call, looks = agency.gh.call, []

    async def pushed(method, path, **kwargs):
        if path == "/pulls/7":
            looks.append(1)
            if len(looks) == 2:
                agency.gh.pr = {**agency.gh.pr, "head": {**agency.gh.pr["head"], "sha": NEW}}
        return await call(method, path, **kwargs)

    monkeypatch.setattr(agency.gh, "call", pushed)
    assert await agency() is None and agency.gh.sent == []


async def test_the_changelog_keeps_its_file_mode(agency, monkeypatch):
    agency.gh.pr["mergeable_state"], call = "dirty", agency.gh.call

    async def executable(method, path, **kwargs):
        if path.startswith("/git/trees/"):
            return {"tree": [{"path": "CHANGELOG.md", "mode": "100755"}]}
        return await call(method, path, **kwargs)

    monkeypatch.setattr(agency.gh, "call", executable)
    await agency()
    assert agency.gh.sent[0][2]["tree"][-1]["mode"] == "100755"


@pytest.mark.parametrize("approved", [True, False])
async def test_a_finished_pull_request_without_a_verdict_is_verified(agency, monkeypatch, approved):
    asked = []

    async def verify(task, result):
        asked.append(task.task_id)
        return {"judge": {"verdict": "APPROVED" if approved else "REJECTED", "notes": "n"}, "independent": True,
                "steps": [{"status": "applied", "executed_checks": ["tests: passed"], "changed_files": ["app.py"]}]}

    monkeypatch.setattr("tasks.independent_verifier.verify", verify)
    agency.gh.comments.clear()
    assert ("verified" if approved else "sent back") in await agency()
    assert len(asked) == 1 and (await agency.now()).status is (TaskStatus.DONE if approved else TaskStatus.IN_PROGRESS)


@pytest.mark.parametrize("on, by, checked", [(OLD, "acme", True), (H, "acme", False), (OLD, "stranger", False)])
async def test_our_failed_verdict_counts_for_its_commit_only(agency, monkeypatch, on, by, checked):
    asked = []

    async def verify(task, result):
        asked.append(task.task_id)
    monkeypatch.setattr("tasks.independent_verifier.verify", verify)
    agency.gh.comments[:] = [{**_verdict(on, "REJECTED"), "user": {"login": by}}]
    await agency()
    assert bool(asked) is checked


@pytest.mark.parametrize("queued", [QUEUED, None])
async def test_a_queued_pull_request_that_gains_a_protected_file_leaves_the_queue(agency, queued):
    agency.gh.pr.update(auto_merge=queued, mergeable_state="blocked")
    agency.gh.files = [{"filename": "config/autonomy.yaml", "status": "modified"}]
    await agency()
    assert agency.gh.pr["auto_merge"] is None
    assert bool(agency.gh.sent) is bool(queued)


async def test_it_leaves_the_queue_also_when_its_newest_verdict_failed(agency):
    agency.gh.pr.update(auto_merge=QUEUED, mergeable_state="blocked")
    agency.gh.files = [{"filename": "config/autonomy.yaml", "status": "modified"}]
    agency.gh.comments[:] = [_verdict(H, "REJECTED")]
    await agency()
    assert agency.gh.pr["auto_merge"] is None
