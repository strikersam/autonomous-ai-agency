"""Agents cannot read or change the host's secrets, whichever file tool they use.

2026-12-23: Altare keeps ``.altare/env``, every secret of the deployment, inside
the app directory, and the chat agent's workspace is that directory.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from agent.tools import WorkspaceTools
from runtimes.adapters.internal_agent import InternalAgentAdapter
from runtimes.base import RuntimeExecutionError
from services.e2b_sandbox import _contained_host_path

SECRET = "hunter2"


@pytest.fixture
def app(tmp_path: Path) -> Path:
    root = tmp_path / "app"
    (root / ".altare").mkdir(parents=True)
    (root / ".altare" / "env").write_text(f"ADMIN_PASSWORD={SECRET}")
    (root / ".env").write_text(f"def key(): {SECRET}")
    (root / "keys.json").write_text(SECRET)
    (root / "main.py").write_text("x = 1")
    (root / "link.txt").symlink_to(root / ".altare" / "env")
    (tmp_path / "outside.txt").write_text(SECRET)
    os.mkfifo(root / "log.fifo")
    return root


PROTECTED = [".altare/env", ".env", "keys.json", "link.txt", "log.fifo", ".altare/../.altare/env", ".altare"]


@pytest.mark.parametrize("path", PROTECTED)
def test_no_tool_opens_a_protected_file(app: Path, path: str) -> None:
    tools = WorkspaceTools(app)
    calls = [
        lambda: tools.read_file(path), lambda: tools.head_file(path), lambda: tools.list_files(path),
        lambda: tools.write_file(path, "x"), lambda: tools.apply_diff(path, "x"),
        lambda: tools.edit_file(path, "nope", "x"),
    ]
    for call in calls:
        with pytest.raises(ValueError, match="protected"):
            call()
    assert SECRET in (app / ".altare" / "env").read_text()


def test_listing_search_and_context_leave_secrets_out(app: Path) -> None:
    tools = WorkspaceTools(app)
    assert [f for f in tools.list_files() if not f.startswith(".Codex")] == ["main.py"]
    assert tools.search_code(SECRET) == [] and tools.file_index(".altare") == []
    targets = [*PROTECTED, "../outside.txt", "key:.env", ".altare/*", "main.py"]
    context = tools.get_context(targets)
    assert SECRET not in context and "x = 1" in context


def test_ordinary_files_and_a_new_env_file_still_work(app: Path) -> None:
    tools = WorkspaceTools(app)
    (app / ".env").unlink()
    assert tools.write_file(".env", "A=1")["bytes"] == 3
    tools.write_file(".env.example", "A=")
    assert tools.read_file(".env.example") == "A="
    assert tools.edit_file("main.py", "x = 1", "x = 2")["error"] == ""


def test_a_sandbox_cannot_overwrite_a_protected_file(app: Path) -> None:
    root = os.path.realpath(app)
    assert _contained_host_path(root, ".altare/env") is None
    assert _contained_host_path(root, "main.py") == os.path.join(root, "main.py")


def test_a_failed_copy_stops_the_task(app: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def full_disk(*_a: object, **_k: object) -> None:
        raise shutil.Error([(str(app / "main.py"), "dst", "No space left on device")])
    monkeypatch.setattr(shutil, "copytree", full_disk)
    with pytest.raises(RuntimeExecutionError, match="private copy"):
        InternalAgentAdapter._create_worktree(str(app), "t")


def test_a_file_deleted_during_the_copy_does_not_stop_the_task(app: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = shutil.copytree

    def raced(*args: object, **kwargs: object) -> None:
        real(*args, **kwargs)
        raise shutil.Error([(str(app / "rotated.log"), "dst", "No such file or directory")])
    monkeypatch.setattr(shutil, "copytree", raced)
    path, tmp = InternalAgentAdapter._create_worktree(str(app), "t")
    assert tmp is not None and (Path(path) / "main.py").exists()
    tmp.cleanup()
