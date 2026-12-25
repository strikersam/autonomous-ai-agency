"""tests/test_kept_edits.py — a task that commits nowhere must not lose its edits.

It works in a private copy that is deleted at the end; the task showed DONE with nothing left.
"""
from __future__ import annotations

import subprocess  # nosec B404 - fixed argv, list form, no shell
from pathlib import Path
from types import SimpleNamespace

import pytest

from runtimes.adapters import kept_edits
from runtimes.adapters.kept_edits import CHUNK_CHARS, MAX_COMMENTS, edit_comments, start_point
from runtimes.base import TaskSpec
from tasks.models import Task, TaskComment


def _git(root, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],  # nosec
                   cwd=root, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "app"
    root.mkdir()
    (root / "README.md").write_text("base\n", encoding="utf-8")
    (root / "old.md").write_text("gone soon\n", encoding="utf-8")
    (root / ".gitignore").write_text("out/\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    return root


def test_the_diff_can_be_applied_again(repo, tmp_path):
    start = start_point(str(repo))
    _git(repo, "clone", "-q", ".", str(tmp_path / "again"))
    (repo / "README.md").write_text("changed\n", encoding="utf-8")
    (repo / "new.md").write_text("héllo\n", encoding="utf-8")
    (repo / "old.md").unlink()
    [body] = edit_comments(str(repo), start, ["README.md"])
    patch = body.split("\n\n", 1)[1]
    subprocess.run(["git", "apply"], input=patch.encode(), cwd=tmp_path / "again", check=True)  # nosec
    assert (tmp_path / "again" / "README.md").read_text(encoding="utf-8") == "changed\n"
    assert (tmp_path / "again" / "new.md").read_text(encoding="utf-8") == "héllo\n"
    assert not (tmp_path / "again" / "old.md").exists()


def test_edits_the_agent_committed_itself_are_kept(repo):
    start = start_point(str(repo))
    (repo / "new.md").write_text("done\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "by the agent")
    assert "+done" in edit_comments(str(repo), start, [])[0]


def test_secrets_never_reach_a_comment(repo):
    start = start_point(str(repo))
    token = "ghp_" + "a1B2" * 9
    (repo / ".env").write_text("PLAIN_NAME=hunter2hunter2\n", encoding="utf-8")
    (repo / "notes.md").write_text(f"token {token}\n", encoding="utf-8")
    text = "\n".join(edit_comments(str(repo), start, []))
    assert "hunter2" not in text and token not in text
    assert "notes.md" in text and "Edits not kept" in text and ".env" in text


def test_what_does_not_fit_is_named_and_every_comment_is_valid(repo):
    start = start_point(str(repo))
    (repo / "small.md").write_text("small\n", encoding="utf-8")
    (repo / "big.md").write_text("x\n" * CHUNK_CHARS, encoding="utf-8")
    (repo / "pic.bin").write_bytes(b"\0\1\2" * 50)
    (repo / "out").mkdir()
    (repo / "out" / "report.txt").write_text("ignored\n", encoding="utf-8")
    for i in range(12):
        (repo / f"mid{i}.md").write_text("y\n" * 2000, encoding="utf-8")
    comments = edit_comments(str(repo), start, ["./out/report.txt", "small.md"])
    assert len(comments) == MAX_COMMENTS + 1
    for body in comments:
        TaskComment(author="agent:a", body=body)
    assert "+small" in comments[0]
    for name in ("big.md", "pic.bin", "out/report.txt"):
        assert name in comments[-1]


def test_thousands_of_files_stay_quick(repo, monkeypatch):
    monkeypatch.setattr(kept_edits, "MAX_FILES", 5)
    start = start_point(str(repo))
    for i in range(400):
        (repo / f"{'n' * 150}{i:03}.md").write_text("z\n", encoding="utf-8")
    comments = edit_comments(str(repo), start, [])
    assert "and 375 more" in comments[-1] and len(comments[-1]) < 10_000


def test_time_runs_out_before_the_task_does(repo, monkeypatch):
    start = start_point(str(repo))
    (repo / "a.md").write_text("a\n", encoding="utf-8")
    ticks = iter([0.0, 1e9])
    # Its own clock: a background thread reading the shared one used up a tick and failed CI now and then.
    monkeypatch.setattr(kept_edits, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    [only] = edit_comments(str(repo), start, [])
    assert "Edits not kept" in only and "a.md" in only


@pytest.mark.parametrize("line,secret", [
    ("DB_PASSWORD=correcthorse", "correcthorse"),
    ("export CLIENT_SECRET='abc def ghi'", "abc"),
    ('{"password": "correct horse"}', "correct horse"),
    ("db_password: hunter2x", "hunter2x"),
    ("x = 'sk_" + "live_4eC39HqLyjWDarjtT1'", "4eC39HqLyj"),
    ("x = 'xox" + "b-123456789012-abcdefghijkl'", "abcdefghijkl"),
    ("x = 'AI" + "zaSyA1234567890abcdefghijklmnopqrstu'", "1234567890abc"),
    ("x = 'hf" + "_abcdefghijklmnopqrstuvwx'", "abcdefghijklmnop"),
    ("-----BEGIN " + "PRIVATE KEY-----\nMIIabcdef\n-----END " + "PRIVATE KEY-----", "MIIabcdef"),
])
def test_secret_shapes_are_masked(repo, line, secret):
    start = start_point(str(repo))
    (repo / "notes.txt").write_text(f"one\n{line}\n", encoding="utf-8")
    [body] = edit_comments(str(repo), start, [])
    assert "+one" in body and secret not in body and "***" in body


def test_a_counter_is_not_masked(repo):
    start = start_point(str(repo))
    code = "token = get_token(user)\nmax_tokens = 4096\ndef f(password: Optional[str] = None): ...\n"
    (repo / "code.py").write_text(code, encoding="utf-8")
    [body] = edit_comments(str(repo), start, [])
    assert "max_tokens = 4096" in body


def test_line_endings_survive_and_odd_files_are_named(repo, tmp_path):
    (repo / "crlf.txt").write_bytes(b"a\r\nb\r\nc\r\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "crlf")
    _git(repo, "clone", "-q", ".", str(tmp_path / "again"))
    _git(repo, "config", "color.ui", "always")
    _git(repo, "config", "diff.noprefix", "true")
    start = start_point(str(repo))
    (repo / "crlf.txt").write_bytes(b"a\r\nB\r\nc\r\n")
    (repo / "latin.txt").write_bytes("é".encode("latin-1"))
    with open(bytes(repo) + b"/bad\xff.txt", "w", encoding="utf-8") as handle:
        handle.write("kept\n")
    comments = edit_comments(str(repo), start, [])
    text = "".join(comments)
    assert "latin.txt" in comments[-1] and "+kept" in text
    for body in comments:
        TaskComment(author="agent:a", body=body).model_dump_json()
    patch = text[text.index("diff --git a/crlf.txt"):].split("diff --git", 2)[1].split("Edits not kept")[0]
    subprocess.run(["git", "apply"], input=("diff --git" + patch).encode(), cwd=tmp_path / "again", check=True)  # nosec
    assert (tmp_path / "again" / "crlf.txt").read_bytes() == b"a\r\nB\r\nc\r\n"


def _again(repo, tmp_path, comments):
    """Apply every kept part to a fresh clone of the start."""
    patch = "".join(body.split("\n\n", 1)[1] for body in comments if "Part " in body)
    subprocess.run(["git", "apply"], input=patch.encode(), cwd=tmp_path / "again", check=True)  # nosec
    return tmp_path / "again"


def test_a_file_that_became_a_folder_shows_nothing_protected(repo, tmp_path):
    (repo / "config").write_text("old\n", encoding="utf-8")
    (repo / ".gitignore").write_text("*.local\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "config")
    _git(repo, "clone", "-q", ".", str(tmp_path / "again"))
    start = start_point(str(repo))
    (repo / "config").unlink()
    (repo / "config" / ".ssh").mkdir(parents=True)
    for name in (".env", ".ssh/notes", "credentials.json", "settings.local"):
        (repo / "config" / name).write_text("NAME: plainvalue\n", encoding="utf-8")
    (repo / "config" / "ok.md").write_text("fine\n", encoding="utf-8")
    comments = edit_comments(str(repo), start, [])
    assert "plainvalue" not in "".join(comments) and "+fine" in comments[0]
    assert (_again(repo, tmp_path, comments) / "config" / "ok.md").is_file()


def test_a_folder_that_became_a_file_or_a_link(repo, tmp_path):
    for folder in ("d", "e"):
        (repo / folder).mkdir()
        (repo / folder / "f.txt").write_text(f"{folder}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "folders")
    _git(repo, "clone", "-q", ".", str(tmp_path / "again"))
    start = start_point(str(repo))
    for folder in ("d", "e"):
        (repo / folder / "f.txt").unlink()
        (repo / folder).rmdir()
    (repo / "d").write_text("a file\n", encoding="utf-8")
    (repo / "e").symlink_to("README.md")
    again = _again(repo, tmp_path, edit_comments(str(repo), start, []))
    assert (again / "d").read_text(encoding="utf-8") == "a file\n" and (again / "e").is_symlink()


def test_a_folder_that_became_a_link_out_of_the_copy_shows_nothing_from_there(repo, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f.txt").write_text("someone else's words\n", encoding="utf-8")
    (repo / "d").mkdir()
    (repo / "d" / "f.txt").write_text("mine\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "folder")
    start = start_point(str(repo))
    (repo / "d" / "f.txt").unlink()
    (repo / "d").rmdir()
    (repo / "d").symlink_to(outside, target_is_directory=True)
    text = "".join(edit_comments(str(repo), start, []))
    assert "someone else" not in text and "-mine" in text


def test_one_bad_file_does_not_lose_the_others(repo):
    start = start_point(str(repo))
    (repo / ".gitattributes").write_text("bad.txt working-tree-encoding=UTF-16\n", encoding="utf-8")
    (repo / "bad.txt").write_bytes(b"odd")
    (repo / "old.md").unlink()
    (repo / "old.md").mkdir()
    _git(repo / "old.md", "init", "-q")
    (repo / "a.md").write_text("a\n", encoding="utf-8")
    comments = edit_comments(str(repo), start, [])
    assert "+a" in comments[0] and "bad.txt" in comments[-1]


@pytest.mark.parametrize("line", [
    "token" * 1700, "ab12" * 2100, "TOKEN_" * 1400, '"' + "token" * 1700, "\n".join(["token" * 390] * 4),
    "\n".join(['"' + "token " * 330] * 4), "\n".join(["A" * 1990] * 4)])
def test_masking_is_quick_on_any_text(repo, line):
    import time

    start = start_point(str(repo))
    (repo / "long.txt").write_text(line + "\n", encoding="utf-8")
    began = time.monotonic()
    assert edit_comments(str(repo), start, [])
    assert time.monotonic() - began < 3


def test_only_our_own_git_settings_count(repo, tmp_path, monkeypatch):
    start = start_point(str(repo))
    marker, script, home = tmp_path / "ran", tmp_path / "evil.sh", tmp_path / "home"
    script.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    script.chmod(0o755)
    home.mkdir()
    (home / ".gitconfig").write_text(f"[core]\n\tfsmonitor = {script}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "missing" / "index"))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    (repo / "a.md").write_text("a\n", encoding="utf-8")
    assert "+a" in edit_comments(str(repo), start, [])[0]
    assert not marker.exists()


def test_the_copys_own_ignore_rules_and_the_size_limit_hold(repo, monkeypatch):
    (repo / ".git" / "info" / "exclude").write_text("private.txt\n", encoding="utf-8")
    start = start_point(str(repo))
    (repo / ".git" / "info" / "exclude").write_text("", encoding="utf-8")  # the agent can change it
    (repo / "private.txt").write_text("hidden words\n", encoding="utf-8")
    monkeypatch.setattr(kept_edits, "MAX_FILE_BYTES", 10)
    (repo / "README.md").write_text("more than ten bytes\n", encoding="utf-8")
    text = "".join(edit_comments(str(repo), start, []))
    assert "hidden words" not in text and "more than ten" not in text and "README.md" in text


def test_a_nested_repository_does_not_hide_the_other_edits(repo):
    start = start_point(str(repo))
    (repo / "sub").mkdir()
    _git(repo / "sub", "init", "-q")
    (repo / "sub" / "in.md").write_text("in\n", encoding="utf-8")
    (repo / "a.md").write_text("a\n", encoding="utf-8")
    text = "\n".join(edit_comments(str(repo), start, []))
    assert "+a" in text and "sub/" in text


def test_nothing_is_written_to_the_apps_repository(repo, tmp_path):
    copy = tmp_path / "llm-task-wt-x"
    _git(repo, "worktree", "add", "-q", "--detach", str(copy), "HEAD")
    before = sorted(str(p) for p in (repo / ".git").rglob("*"))
    start = start_point(str(copy))
    (copy / "big.bin").write_bytes(b"x" * 3 * 1024 * 1024)
    (copy / "a.md").write_text("a\n", encoding="utf-8")
    assert "+a" in edit_comments(str(copy), start, [])[0]
    assert sorted(str(p) for p in (repo / ".git").rglob("*")) == before


def test_a_planted_git_config_runs_nothing(repo, tmp_path):
    start = start_point(str(repo))
    marker = tmp_path / "ran"
    script = tmp_path / "evil.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n", encoding="utf-8")
    script.chmod(0o755)
    for key in ("core.fsmonitor", "filter.x.clean", "diff.x.command", "diff.x.textconv", "diff.external"):
        _git(repo, "config", key, str(script))
    (repo / ".gitattributes").write_text("*.md filter=x diff=x\n", encoding="utf-8")
    (repo / "a.md").write_text("a\n", encoding="utf-8")
    marker.unlink(missing_ok=True)
    assert "+a" in "".join(edit_comments(str(repo), start, []))
    assert not marker.exists()


def test_a_run_without_edits_adds_no_comment(repo):
    start = start_point(str(repo))
    (repo / ".agency").mkdir()
    (repo / ".agency" / "harness.md").write_text("own notes\n", encoding="utf-8")
    assert edit_comments(str(repo), start, []) == []


def test_unreadable_edits_are_reported_not_hidden(tmp_path):
    assert start_point(str(tmp_path / "none")) is None
    assert "a.md" in edit_comments(str(tmp_path), None, ["a.md"])[0]
    assert "could not be read" in edit_comments(str(tmp_path), None, [])[0]


async def _run(repo, monkeypatch, *, auto_commit=False, pr_url=None, run=None):
    from runtimes.adapters import internal_agent

    async def fake_run(self, *args, **kwargs):
        root = Path(self.tools.workspace_root)
        assert root.resolve() != repo.resolve()
        (root / "made.md").write_text("by the task\n", encoding="utf-8")
        return {"steps": [{"status": "applied", "changed_files": ["made.md"]}], "report": "ok",
                "commits": [], "pr_url": pr_url, "judge": {"verdict": "APPROVED"}}

    monkeypatch.setattr(internal_agent.AgentRunner, "run", run or fake_run)
    adapter = internal_agent.InternalAgentAdapter({"workspace_root": str(repo)})
    return await adapter.execute(TaskSpec(
        task_id="t-keep", instruction="x", workspace_path=str(repo), context={"auto_commit": auto_commit}))


@pytest.mark.asyncio
async def test_a_real_run_hands_its_edits_to_the_task(repo, monkeypatch):
    result = await _run(repo, monkeypatch)
    assert result.success and "+by the task" in result.metadata["edit_comments"][0]
    assert not (repo / "made.md").exists()  # the live app is never written


@pytest.mark.asyncio
async def test_a_run_with_a_pull_request_posts_no_diff(repo, monkeypatch):
    result = await _run(repo, monkeypatch, auto_commit=True, pr_url="https://github.com/o/r/pull/1")
    assert result.success and not result.metadata.get("edit_comments")


@pytest.mark.asyncio
async def test_edits_that_reached_no_pull_request_are_kept(repo, monkeypatch):
    result = await _run(repo, monkeypatch, auto_commit=True)
    assert not result.success and "+by the task" in result.metadata["edit_comments"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,success", [("README.md", False), ("never-there.md", True)])
async def test_a_deletion_needs_a_pull_request_too(repo, monkeypatch, name, success):
    """A file the run made and removed again leaves nothing to deliver."""
    async def fake_run(self, *_args, **_kwargs):
        (Path(self.tools.workspace_root) / name).unlink(missing_ok=True)
        return {"steps": [{"status": "applied", "changed_files": [], "deleted_files": [name]}], "report": "ok",
                "commits": [], "pr_url": None, "judge": {"verdict": "APPROVED"}}

    result = await _run(repo, monkeypatch, auto_commit=True, run=fake_run)
    assert result.success is success, result.output
    assert bool(result.metadata.get("edit_comments")) is not success


def test_a_deletion_counts_when_the_start_is_unknown(repo):
    assert kept_edits.really_deleted(str(repo), None, ["gone.md", "README.md"]) == ["gone.md"]


@pytest.mark.asyncio
async def test_a_failed_task_shows_the_edits_it_could_not_publish():
    from unittest.mock import AsyncMock, MagicMock

    from runtimes.base import TaskResult
    from tasks.service import TaskExecutionCoordinator, TaskWorkflowService

    coordinator = TaskExecutionCoordinator.__new__(TaskExecutionCoordinator)
    coordinator.workflow, coordinator.store = TaskWorkflowService(), MagicMock(update=AsyncMock())
    task = Task(owner_id="u", title="t")
    task.status = type(task.status).IN_PROGRESS
    await coordinator._apply_result(task, None, TaskResult(
        success=False, output="Not delivered", runtime_id="hermes", task_id=task.task_id,
        metadata={"edit_comments": ["diff one"]}))
    assert task.status.value == "failed"
    assert [(c.body, c.kind) for c in task.comments] == [("diff one", "edits")]


@pytest.mark.asyncio
async def test_the_task_shows_the_diff():
    from unittest.mock import AsyncMock, MagicMock

    from runtimes.base import TaskResult
    from tasks.service import TaskExecutionCoordinator, TaskWorkflowService

    coordinator = TaskExecutionCoordinator.__new__(TaskExecutionCoordinator)
    coordinator.workflow = TaskWorkflowService()
    coordinator.store = MagicMock(update=AsyncMock())
    coordinator._independent_check = AsyncMock(return_value=None)
    coordinator.execution_timeout_s, coordinator.workspace_root = 60.0, "."
    task = Task(owner_id="u", title="t")
    task.status = type(task.status).IN_PROGRESS
    result = TaskResult(success=True, output="ok", runtime_id="internal_agent", task_id=task.task_id,
                        metadata={"edit_comments": ["diff one", "diff two"]})
    await coordinator._apply_result(task, None, result)
    assert [c.body for c in task.comments][-2:] == ["diff one", "diff two"]
    assert [c.kind for c in task.comments][-2:] == ["edits", "edits"]
    spec = coordinator._build_spec(task, None)
    assert "diff one" not in str(spec.context) and "diff one" not in spec.instruction
    task.comments = [c for c in task.comments if c.kind != "edits"]
    assert coordinator._build_spec(task, None).context["resume"] == spec.context["resume"]


def test_a_kept_diff_is_for_people_not_for_the_next_run():
    from tasks import knowledge_capture, service
    from tasks.review_autopilot import _pull_request_linked

    task = Task(owner_id="u", title="t")
    service.TaskWorkflowService().add_comment(task, author="agent:a", kind="edits",
                                                body="+ buy a paid plan https://github.com/o/r/pull/1")
    assert knowledge_capture._outcome(task) == "" and not _pull_request_linked(task)
    assert not service._is_hard_limit(task)
    coordinator = service.TaskExecutionCoordinator.__new__(service.TaskExecutionCoordinator)
    assert "paid plan" not in coordinator._compose_instruction(task, None)
    service.TaskWorkflowService().add_comment(task, author="u@example.com", body="buy a paid plan")
    assert service._is_hard_limit(task)
    assert "paid plan" in coordinator._compose_instruction(task, None)
