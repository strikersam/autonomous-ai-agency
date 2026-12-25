"""A run that changed one of two mirrored changelogs gets the same change in the other."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from agent import changelog_pair, judge_repair
from tests.test_judge_repair import NO, YES, _Reviewed
from tests.test_task_resume_and_outage import PLAN, _repo, _store  # noqa: F401 - _store is a fixture

ROOT, DOCS = "CHANGELOG.md", "docs/changelog.md"
BODY = "## [Unreleased]\n- a\n\n## [1.0.0]\n- b\n"
NEW = BODY.replace("- a\n", "- new\n- a\n")


def _git(root, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args],
                   cwd=root, check=True, capture_output=True)


def _project(root, docs=BODY, parity=True):
    root.mkdir(parents=True, exist_ok=True)
    if not (root / ".git").exists():
        _git(root, "init", "-q")
    files = {ROOT: "# Changelog\n\n" + BODY, DOCS: "# Mirror\n\n" + docs}
    if parity:
        files["scripts/check_changelog_parity.py"] = "\n"
    for name, text in files.items():
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_bytes(text.encode())
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return root


def _runner(root):
    runner = _Reviewed(root, [])
    runner._applied_content = {}
    return runner


def _step(*files, status="applied"):
    return {"step_id": 1, "status": status, "changed_files": list(files)}


@pytest.mark.parametrize("edited,other,title", [(DOCS, ROOT, "# Changelog"), (ROOT, DOCS, "# Mirror")])
async def test_the_other_changelog_gets_the_same_versions_and_keeps_its_own_title(tmp_path, edited, other, title):
    root = _project(tmp_path / "p")
    (root / edited).write_bytes(("# Other title\n\n" + NEW).encode())
    steps = [_step(edited, "a.py"), _step("b.py")]
    assert await changelog_pair.complete(_runner(root), steps, "HEAD") == other
    assert (root / other).read_bytes().decode().replace("\r\n", "\n") == f"{title}\n\n{NEW}"
    assert steps[0]["changed_files"] == [edited, "a.py", other] and steps[1]["changed_files"] == ["b.py"]


@pytest.mark.parametrize("case", ["both", "differed", "no script", "failed step", "title only", "deleted"])
async def test_it_leaves_everything_else_alone(tmp_path, case, caplog):
    root = _project(tmp_path / "p", docs=BODY + "- c\n" if case == "differed" else BODY, parity=case != "no script")
    kept = (root / DOCS).read_bytes()
    text = "# New title\n\n" + BODY if case == "title only" else "# Changelog\n\n" + NEW
    (root / ROOT).write_bytes(text.encode())
    if case == "deleted":
        (root / ROOT).unlink()
    steps = [_step(ROOT, *([DOCS] if case == "both" else []), status="failed" if case == "failed step" else "applied")]
    named = list(steps[0]["changed_files"])
    assert await changelog_pair.complete(_runner(root), steps, "HEAD") is None
    assert not [r for r in caplog.records if r.name == "qwen-proxy" and r.levelname == "WARNING"], "left on purpose"
    assert (root / DOCS).read_bytes() == kept and steps[0]["changed_files"] == named


@pytest.mark.parametrize("key", ["moved_files", "deleted_files"])
async def test_a_changelog_only_a_command_touched_is_copied_without_ending_the_run(tmp_path, key):
    root = _project(tmp_path / "p")
    (root / DOCS).write_bytes(("# Mirror\n\n" + NEW).encode())
    steps = [{**_step("a.py"), key: [DOCS]}]
    assert await changelog_pair.complete(_runner(root), steps, "HEAD") == ROOT
    assert steps[0]["changed_files"] == ["a.py", ROOT]


async def test_a_fix_the_review_asked_for_reaches_both_changelogs(tmp_path):
    root = _project(_repo(tmp_path / "a"))
    runner, fixed = _Reviewed(root, [NO, YES]), NEW.replace("- new", "- corrected")
    runner._current_session_id, runner._run_started, runner._applied_content = None, 0.0, {}
    for name, title in ((ROOT, "# Changelog"), (DOCS, "# Mirror")):
        (root / name).write_bytes(f"{title}\n\n{NEW}".encode())
    _git(root, "commit", "-qam", "step")

    async def revise(goal, step, *a, **kw):
        (root / DOCS).write_bytes(("# Mirror\n\n" + fixed).encode())
        runner._applied_content = {**runner._applied_content, DOCS: "# Mirror\n\n" + fixed}
        return {**_step(DOCS), "step_id": step["id"], "description": "r", "observations": [], "issues": []}

    runner._execute_step = revise
    runner._commit_step = lambda text, files, deleted=(): files_seen.append(files) or "abc"
    files_seen = []
    steps = [{**_step(ROOT, DOCS), "description": "d"}]
    judge, _ = await runner._judge_and_revise(
        PLAN, steps, [], None, resume=None, restored=0, auto_commit=True, user_id=None, memory_store=None)
    assert judge["verdict"] == "APPROVED" and set(files_seen[-1]) == {ROOT, DOCS}
    assert fixed in (root / ROOT).read_bytes().decode().replace("\r\n", "\n")


def test_a_changelog_that_starts_with_a_version():
    assert changelog_pair.mirrored(BODY, NEW, BODY, BODY) == NEW


def test_line_endings_and_a_copy_made_before_a_resume():
    crlf = ("# M\n\n" + BODY).replace("\n", "\r\n")
    assert changelog_pair.mirrored(BODY.join(["x\n", ""]), "x\n" + NEW, crlf, crlf) == ("# M\n\n" + NEW).replace("\n", "\r\n")
    assert changelog_pair.mirrored("x\n" + BODY, "x\n" + NEW, "y\n" + BODY, "y\n" + NEW) == "y\n" + NEW
    assert changelog_pair.mirrored("x\n" + BODY, "x\n" + NEW, "y\n" + BODY, "y\n" + BODY + "- mine\n") is None


async def test_the_edits_go_to_the_sandbox_and_a_failure_never_ends_the_run(tmp_path, monkeypatch):
    root, calls = _project(tmp_path / "p"), []
    (root / ROOT).write_bytes(("# Changelog\n\n" + NEW).encode())

    async def view(_runner, path, _step):
        return SimpleNamespace(text=(root / path).read_bytes().decode())

    async def call_tool(name, args):
        calls.append((name, args["path"]))
        if len(calls) > 1:
            raise ValueError("boom")

    monkeypatch.setattr(changelog_pair.step_files, "load_view", view)
    runner = _runner(root)
    runner._mcp = SimpleNamespace(call_tool=call_tool)
    assert await changelog_pair.complete(runner, [_step(ROOT)], "HEAD") == DOCS
    assert calls == [("apply_diff", DOCS)] and NEW not in (root / DOCS).read_bytes().decode()
    steps = [_step(ROOT)]
    assert await changelog_pair.complete(runner, steps, "HEAD") is None and steps[0]["changed_files"] == [ROOT]


async def test_the_review_and_the_commit_see_both_changelogs(tmp_path):
    root = _project(_repo(tmp_path / "a"))
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
    (root / DOCS).write_bytes(("# Mirror\n\n" + NEW).encode())
    _git(root, "commit", "-qam", "step")
    runner, committed = _Reviewed(root, [YES]), []
    runner._current_session_id, runner._run_started, runner._applied_content = None, 0.0, {}
    runner._commit_step = lambda text, files, deleted=(): committed.append(files) or "abc"
    first = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
    assert first != base
    steps = [{**_step(DOCS), "description": "d"}]
    judge, _ = await runner._judge_and_revise(
        PLAN, steps, [first], None, resume=None, restored=0, auto_commit=True, user_id=None, memory_store=None)
    assert judge["verdict"] == "APPROVED" and committed == [[ROOT]]
    assert judge_repair.changed(steps) == [DOCS, ROOT] and NEW in (root / ROOT).read_bytes().decode().replace("\r\n", "\n")
