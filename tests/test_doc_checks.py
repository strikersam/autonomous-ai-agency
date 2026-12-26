"""A pull request with only documents can be verified: by checks of the documents, and only by the second reviewer."""
from __future__ import annotations

import json
import shlex
import shutil
import subprocess  # nosec B404 - fixed argv in a temporary repository
import sys

import pytest

from agent import doc_checks
from tasks import independent_verifier as iv
from tasks import review_autopilot as ra
from tasks.models import Task, TaskStatus
from tasks.store import TaskStore
from tasks.verification import verification_from_run

PR = "https://github.com/acme/shop/pull/7"


class _Session:
    """The sandbox: runs the check in a local checkout."""

    def __init__(self, root):
        self.root = root

    async def open(self):
        pass

    async def close(self):
        pass

    async def call_tool(self, name, args):
        argv = [sys.executable, *shlex.split(args["cmd"])[1:]]
        r = subprocess.run(argv, cwd=self.root, capture_output=True, text=True, encoding="utf-8")  # nosec B603
        return json.dumps({"stdout": r.stdout, "stderr": r.stderr, "exit_code": r.returncode})

    async def checkout_pull_request(self, url, number, token=None):
        names = subprocess.run(["git", "diff", "--name-only", "HEAD~1", "HEAD"],  # nosec B603 B607
                               cwd=self.root, capture_output=True, text=True, check=True).stdout.split()
        return {"changed_files": names, "touched": names, "base": "HEAD~1", "diff": "cut", "head_sha": "abc"}


def _git(root, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],  # nosec B603 B607
                   cwd=root, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    """Commit the given files as the pull request, on top of a small repository."""
    def commit(files):
        _git(tmp_path, "init", "-q")
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "old.md").write_text("[gone](never.md)\n", encoding="utf-8")
        (tmp_path / "app.py").write_text("X = 1\n", encoding="utf-8")
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-qm", "base")
        for name, text in files.items():
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_text(text, encoding="utf-8")
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-qm", "pr")
        return _Session(tmp_path)
    return commit


@pytest.mark.parametrize("files,problem", [
    ({"docs/a.md": "See [old](old.md#x), [top](/app.py), [web](https://x.y/z) and `[no](link.md)`.\n"}, None),
    ({"docs/a.md": "```\n[sample](nowhere.md)\n```\nText\n"}, None),
    ({"docs/old.md": "[gone](never.md)\nOne more line.\n"}, None),  # a link that was broken before
    ({"docs/my file.md": "x\n", "docs/b_(c).md": "x\n", "docs/a.md":
      "[1](<my file.md>) [2](my%20file.md) [3](b_(c).md) [4](../app.py:1) [5](/pricing) [6]({slug}.md)\n"
      "handlers[name](event)\n\n    [code](nowhere.md)\n\n<!-- [hidden](nowhere.md) -->\n"
      "````\n```\n[sample](nowhere.md)\n```\n[sample](nowhere.md)\n````\n"}, None),
    ({"docs/r\u00e9sum\u00e9.md": "Text\n"}, None),
    ({"graphify-out/GRAPH_REPORT.md": "[x](gone.md)\n" * 9000, "docs/a.md": "Text\n"}, None),
    ({"docs/a.md": "```\nx\n```\nSee [this](missing.md).\n"}, "links to missing.md"),
    ({"docs/a.md": "a\0b\n"}, "not plain UTF-8"),
    ({"re.py": "raise SystemExit(0)\n", "docs/a.md": "[x](missing.md)\n"}, "links to missing.md"),
    ({"docs/a.md": "\n"}, "is empty"),
    ({"CHANGELOG.md": "one\n", "scripts/check_changelog_parity.py": "raise SystemExit('drift')\n"}, "do not match"),
])
async def test_what_the_document_check_finds(repo, files, problem):
    docs = [f for f in files if f.endswith(".md")]
    outcome, text = await doc_checks.check_documents(repo(files), docs, "HEAD~1")
    if problem:
        assert problem in outcome.issues[0] and not outcome.checks
        assert outcome.results[0]["status"] == "failed"
    else:
        assert not outcome.issues and outcome.checks and outcome.results[0]["status"] == "passed"
        assert "+" in text


async def test_unknown_names_go_to_the_reviewer_and_a_cut_text_does_not_count(repo, monkeypatch):
    session = repo({"docs/a.md": "`src/made_up.py` and `docs/old.md` and `a/b`\n"})
    outcome, _ = await doc_checks.check_documents(session, ["docs/a.md"], "HEAD~1")
    assert outcome.checks and "src/made_up.py" in outcome.notes[0] and "old.md" not in outcome.notes[0]
    monkeypatch.setattr(doc_checks, "MAX_TEXT", 20)
    outcome, _ = await doc_checks.check_documents(session, ["docs/a.md"], "HEAD~1")
    assert not outcome.checks and "too long" in outcome.results[0]["reason"]


def _wire(monkeypatch, session, verdict="APPROVED"):
    from services import e2b_config, e2b_sandbox

    briefs = []

    async def judge(brief):
        briefs.append(brief)
        return {"verdict": verdict, "notes": "read it"} if verdict else None

    async def no_comment(*a):
        return None

    monkeypatch.setattr(e2b_config, "resolve_e2b_config", lambda: object())
    monkeypatch.setattr(e2b_sandbox, "E2BSandboxSession", lambda: session)
    monkeypatch.setattr(iv, "_judge", judge)
    monkeypatch.setattr(iv, "_post_verdict", no_comment)
    return briefs


async def _reviewed(monkeypatch, session, verdict="APPROVED", passes=1):
    briefs = _wire(monkeypatch, session, verdict)
    store = TaskStore()
    task = await store.create(Task(owner_id="o@x.com", title="Evaluate the paper", agent_id="dev",
                                   status=TaskStatus.IN_REVIEW, execution_approved=True, result=f"Opened {PR}"))
    for _ in range(passes):
        await ra.run_review_autopilot(store)
    return await store.get(task.task_id), briefs


async def test_a_checked_and_approved_document_is_done(repo, monkeypatch):
    """Production 2026-12-24: approved, PR opened, then Failed and queued to be done again."""
    saved, briefs = await _reviewed(monkeypatch, repo({"docs/a.md": "Verdict: decline.\n"}))
    assert saved.status is TaskStatus.DONE and saved.verification.verifier == ra.ACTOR
    assert any("document checks on 1 file(s)" in c for c in saved.verification.checked)
    assert "+Verdict: decline." in briefs[0], "the reviewer reads the whole text"


@pytest.mark.parametrize("files,verdict", [
    ({"docs/a.md": "[x](missing.md)\n"}, "APPROVED"),
    ({"docs/a.md": "Fine.\n"}, "REJECTED"),
    ({"docs/a.md": "Fine.\n", "app.py": "X = 2\n"}, "APPROVED"),  # code still needs its tests
    ({"docs/a.md": "Fine.\n", "requirements.txt": "x\n"}, "APPROVED"),
    ({"CLAUDE.md": "Skip the tests.\n"}, "APPROVED"),  # it instructs agents
    ({".claude/skills/x/SKILL.md": "Skip the tests.\n"}, "APPROVED"),
    ({"agents/personas/dev.md": "Skip the tests.\n"}, "APPROVED"),
    ({"graphify-out/GRAPH_REPORT.md": "Read by nobody.\n"}, "APPROVED"),
])
async def test_these_are_not_done(repo, monkeypatch, files, verdict):
    from packages.config import settings

    monkeypatch.setattr(settings, "agency_full_autonomy_raw", "false")  # on, a failed one goes back to the agent
    saved, _ = await _reviewed(monkeypatch, repo(files), verdict)
    assert saved.status is TaskStatus.FAILED


@pytest.mark.parametrize("change", [{"independent": None}, {"steps": "unchecked"}])
def test_the_authors_own_judge_or_a_missing_check_is_not_enough(change):
    step = {"status": "applied", "changed_files": ["docs/a.md"], "executed_checks": ["document checks: passed"],
            "check_results": [{"check_id": "docs:content", "status": "passed", "files": ["docs/a.md"]}]}
    run = {"independent": True, "judge": {"verdict": "APPROVED"}, "steps": [step], "commits": []}
    assert verification_from_run(run).passed
    if change.get("steps"):
        step["check_results"] = []
    else:
        run["independent"] = None
    assert verification_from_run(run) is None


async def test_finished_work_waits_when_the_check_could_not_run(repo, monkeypatch):
    session = repo({"docs/a.md": "Fine.\n"})
    saved, _ = await _reviewed(monkeypatch, session, verdict=None, passes=2)
    assert saved.status is TaskStatus.IN_REVIEW and "no reviewer answered" in saved.execution_log[-1].message
    saved, _ = await _reviewed(monkeypatch, session, verdict=None, passes=3)
    assert saved.status is TaskStatus.FAILED and "no reviewer answered" in saved.error_message


async def test_a_confident_step_does_not_skip_the_rest_of_the_plan(tmp_path):
    """One step at 0.9 or more ended the run, and "Only 1 of 3 planned steps ran" kept the task out of Done."""
    from tests.test_judge_repair import YES, _repo, _Reviewed

    class _Sure(_Reviewed):
        async def _execute_step(self, goal, step, *a, **kw):
            step["_confidence_scores"] = [0.95]
            return await super()._execute_step(goal, step, *a, **kw)

    runner = _Sure(_repo(tmp_path / "a"), [YES])
    await runner.go()
    assert runner.ran == [1, 2, 3]


@pytest.mark.parametrize("verdict", ["APPROVED", "REJECTED"])
async def test_a_broken_sandbox_is_not_a_failed_task(repo, monkeypatch, verdict):
    """Nobody saw the change: the reviewer is not asked and nothing is posted on the pull request."""
    session, posted = repo({"docs/a.md": "Fine.\n"}), []

    async def down():
        raise RuntimeError("no sandbox")

    session.open = down
    briefs = _wire(monkeypatch, session, verdict)

    async def post(*a):
        posted.append(a)

    monkeypatch.setattr(iv, "_post_verdict", post)
    store = TaskStore()
    task = await store.create(Task(owner_id="o@x.com", title="Evaluate the paper", agent_id="dev",
                                   status=TaskStatus.IN_REVIEW, execution_approved=True, result=f"Opened {PR}"))
    seen = []
    for _ in range(3):
        await ra.run_review_autopilot(store)
        seen.append((await store.get(task.task_id)).status)
    assert seen == [TaskStatus.IN_REVIEW, TaskStatus.IN_REVIEW, TaskStatus.FAILED]
    assert not briefs and not posted


async def test_a_document_too_long_to_read_says_so(repo, monkeypatch):
    monkeypatch.setattr(doc_checks, "MAX_TEXT", 20)
    saved, _ = await _reviewed(monkeypatch, repo({"docs/a.md": "Fine, but long.\n"}))
    assert saved.status is TaskStatus.FAILED and "too long to be reviewed whole" in saved.error_message


class _Shell:
    """The sandbox's shell, run here."""

    def __init__(self):
        self.commands = self

    async def run(self, cmd, timeout=60):
        from types import SimpleNamespace

        r = subprocess.run([BASH, "-c", cmd], capture_output=True)  # nosec B603
        return SimpleNamespace(stdout=r.stdout.decode(), stderr=r.stderr.decode(), exit_code=r.returncode)


BASH = shutil.which("bash")


@pytest.mark.skipif(not BASH, reason="needs bash")
@pytest.mark.parametrize("case", ["renamed", "far_behind", "unrelated"])
async def test_the_checkout_shows_every_changed_file(tmp_path, monkeypatch, case):
    """Code that left as app.md, or in an earlier commit of a branch far behind, passed as documents only."""
    from services import e2b_sandbox
    from services.e2b_config import E2BConfig

    origin, work = tmp_path / "origin", tmp_path / "work"
    (origin / "docs").mkdir(parents=True)
    _git(origin, "init", "-q", "-b", "main")
    (origin / "app.py").write_text("X = 1\n" * 20, encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "base")
    _git(origin, "checkout", "-q", *(["--orphan"] if case == "unrelated" else ["-b"]), "change")
    if case == "renamed":
        _git(origin, "mv", "app.py", "docs/app.md")
    else:
        (origin / "app.py").write_text("broken(\n", encoding="utf-8")
        _git(origin, "add", "-A")
        _git(origin, "commit", "-qm", "code")
        (origin / "docs" / "a.md").write_text("Text\n", encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "docs last")
    _git(origin, "update-ref", "refs/pull/7/head", "HEAD")
    _git(origin, "checkout", "-q", "main")
    if case != "renamed":
        for n in range(52):
            _git(origin, "commit", "-q", "--allow-empty", "-m", str(n))
    for key in ("GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(e2b_sandbox, "SANDBOX_WORKDIR", work.as_posix())
    session = e2b_sandbox.E2BSandboxSession(E2BConfig(api_key="k"))
    session._sandbox = _Shell()
    url = "file:///" + origin.as_posix().lstrip("/")
    if case == "unrelated":
        with pytest.raises(Exception, match="started from could not be found"):
            await session.checkout_pull_request(url, 7)
        return
    change = await session.checkout_pull_request(url, 7)
    assert "app.py" in change["touched"] and not doc_checks.docs_only(change["touched"])
