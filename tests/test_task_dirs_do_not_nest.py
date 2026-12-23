"""tests/test_task_dirs_do_not_nest.py — task copies must not fill the disk.

Production 2026-12-23: on Altare the temporary folder is the app folder itself, so each
private copy of the workspace contained every earlier task folder, nested several levels
deep. The disk reached 25 GB of 15 GB and the host refused to start the server.
"""
from __future__ import annotations

import os
import tempfile
import time

import pytest

from runtimes.adapters import workspace_baseline as wb

LEFTOVERS = ("llm-task-copy-t0-abc", "llm-task-clone-t0-abc", "llm-task-wt-t0", "task-resume-abc",
             "llm-task-bounty-abc", "llm-task-altr-abc", "llm-task-preflight-abc")


@pytest.fixture
def app_dir(tmp_path, monkeypatch):
    """An app folder that is also the temporary folder, as on Altare."""
    (tmp_path / "app.py").write_text("x = 1\n")
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "service.py").write_text("y = 2\n")
    for name in (*LEFTOVERS, ".venv"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "big.bin").write_bytes(b"0" * 1000)
    (tmp_path / "tasks" / "llm-task-schema.json").write_text("{}")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


def _age(path, hours: float) -> None:
    then = time.time() - hours * 3600
    os.utime(path, (then, then))


def test_a_task_copy_leaves_out_other_task_folders_and_the_virtualenv(app_dir):
    from runtimes.adapters.internal_agent import InternalAgentAdapter

    adapter = InternalAgentAdapter.__new__(InternalAgentAdapter)
    path, tmp = adapter._create_worktree(str(app_dir), "t1")
    try:
        assert sorted(n for n in os.listdir(path) if n != ".git") == ["app.py", "tasks"]
        # A project's own file is kept, even when it is named like a task folder.
        assert sorted(os.listdir(os.path.join(path, "tasks"))) == ["llm-task-schema.json", "service.py"]
    finally:
        tmp.cleanup()


def test_startup_removes_only_old_task_folders(app_dir):
    for name in LEFTOVERS:
        _age(app_dir / name, 48)
    (app_dir / "llm-task-copy-running-xyz").mkdir()
    _age(app_dir / "llm-task-copy-running-xyz", 23)  # a task may run for 24 h
    (app_dir / "llm-task-copy-notes.txt").write_text("a file, not a folder")
    _age(app_dir / "llm-task-copy-notes.txt", 48)
    _age(app_dir / "tasks", 48)

    assert wb.remove_leftover_task_dirs() == 6
    left = set(os.listdir(app_dir))
    assert {"app.py", "tasks", ".venv", "llm-task-copy-running-xyz", "llm-task-copy-notes.txt"} <= left
    # A worktree is registered with git, which removes it itself.
    assert left & set(LEFTOVERS) == {"llm-task-wt-t0"}


def test_a_new_copy_does_not_look_old(app_dir, monkeypatch):
    from runtimes.adapters import internal_agent

    monkeypatch.setattr(internal_agent, "git_baseline", lambda path: False)
    adapter = internal_agent.InternalAgentAdapter.__new__(internal_agent.InternalAgentAdapter)
    source = app_dir / "tasks"
    _age(source, 48)
    path, tmp = adapter._create_worktree(str(source), "t1")
    try:
        wb.remove_leftover_task_dirs()
        assert os.path.exists(os.path.join(path, "service.py"))
    finally:
        tmp.cleanup()


def test_every_temporary_folder_uses_a_name_the_cleanup_knows():
    """A temp folder with another name would leak on Altare, and be copied into tasks."""
    import re
    from pathlib import Path

    root = Path(wb.__file__).resolve().parents[2]
    call = re.compile(r"(?:mkdtemp|TemporaryDirectory)\((?:prefix=f?\"([^\"]*)\")?")
    bad = [
        f"{path.relative_to(root)}: {match.group(0)}"
        for folder in ("agent", "agents", "backend", "packages", "runtimes", "services", "tasks", "workspace")
        for path in (root / folder).rglob("*.py")
        for match in call.finditer(path.read_text(encoding="utf-8"))
        if not (match.group(1) or "").startswith(("llm-task-", "task-resume-"))
    ]
    assert not bad


def test_a_link_is_never_followed(app_dir, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    (outside / "keep.txt").write_text("keep")
    link = app_dir / "llm-task-copy-link"
    link.symlink_to(outside, target_is_directory=True)
    os.utime(link, (0, 0), follow_symlinks=False)
    _age(outside, 48)
    wb.remove_leftover_task_dirs()
    assert (outside / "keep.txt").exists()


def test_an_unreadable_temp_folder_is_not_an_error(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))
    assert wb.remove_leftover_task_dirs() == 0


def test_app_startup_clears_leftovers(app_dir):
    from fastapi.testclient import TestClient

    from backend.server import app

    old = app_dir / "llm-task-copy-t0-abc"
    _age(old, 48)
    with TestClient(app):
        deadline = time.time() + 10
        while old.exists() and time.time() < deadline:
            time.sleep(0.05)
    assert not old.exists()
