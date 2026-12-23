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


# ── a temporary folder that is too small (production 2026-12-23) ──────────────

@pytest.fixture
def disks(tmp_path, monkeypatch):
    """An app folder with room and a separate temporary folder; sizes can be changed."""
    app, tmp = tmp_path / "app", tmp_path / "tmp"
    app.mkdir(), tmp.mkdir()
    free = {str(app): 50 * 1024 ** 3, str(tmp): 80 * 1024 ** 2}
    monkeypatch.setattr(wb.shutil, "disk_usage", lambda path: type("Usage", (), {"free": free[str(path)]})())
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    monkeypatch.setattr(wb, "_replaced_temp_dir", None)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", "/unset-after-the-test")
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES")
    return app, tmp, free


def test_a_small_temp_folder_is_replaced_by_one_on_the_app_disk(disks):
    app, _tmp, _free = disks
    assert wb.use_roomy_temp_dir(str(app)) == str(app / "llm-task-tmp")
    assert tempfile.mkdtemp().startswith(str(app / "llm-task-tmp"))
    # A copy of the app leaves it out, with everything in it.
    assert wb.copy_ignore(str(app), str(app), ["llm-task-tmp"]) == {"llm-task-tmp"}


def test_a_temp_folder_with_room_is_kept(disks):
    app, tmp, free = disks
    free[str(tmp)] = 5 * 1024 ** 3
    assert wb.use_roomy_temp_dir(str(app)) == str(tmp) == tempfile.gettempdir()
    assert not (app / "llm-task-tmp").exists()


def test_the_app_folder_itself_is_never_the_temp_folder(disks):
    """Python falls back to it when /tmp is full, which mixed task folders with the app."""
    app, _tmp, _free = disks
    tempfile.tempdir = str(app)
    assert wb.use_roomy_temp_dir(str(app)) == str(app / "llm-task-tmp")


def test_the_temp_folder_is_kept_when_the_app_disk_is_no_better(disks):
    app, tmp, free = disks
    free[str(app)] = 10 * 1024 ** 2
    assert wb.use_roomy_temp_dir(str(app)) == str(tmp)


def test_a_folder_that_cannot_be_made_is_not_an_error(disks):
    app, tmp, _free = disks
    (app / "llm-task-tmp").write_text("a file is in the way")
    assert wb.use_roomy_temp_dir(str(app)) == str(tmp) == tempfile.gettempdir()


def test_app_startup_picks_the_temp_folder(monkeypatch):
    from fastapi.testclient import TestClient

    from backend.server import app

    calls = []
    monkeypatch.setattr(wb, "use_roomy_temp_dir", lambda: calls.append(1))
    with TestClient(app):
        assert calls == [1]


def test_leftovers_are_cleared_wherever_an_earlier_start_made_them(disks):
    app, tmp, _free = disks
    wb.use_roomy_temp_dir(str(app))
    places = (app, tmp, app / "llm-task-tmp")
    for place in places:
        (place / "llm-task-copy-old").mkdir()
        _age(place / "llm-task-copy-old", 48)
    _age(app / "llm-task-tmp", 48)
    assert wb.remove_leftover_task_dirs(app_dir=str(app)) == 3
    assert not [place for place in places if (place / "llm-task-copy-old").exists()]
    assert (app / "llm-task-tmp").is_dir()


def test_the_app_disk_folder_is_cleared_when_it_is_not_in_use(disks):
    app, tmp, free = disks
    (app / "llm-task-tmp" / "llm-task-copy-old").mkdir(parents=True)
    _age(app / "llm-task-tmp" / "llm-task-copy-old", 48)
    free[str(tmp)] = 5 * 1024 ** 3
    assert wb.use_roomy_temp_dir(str(app)) == str(tmp)
    assert wb.remove_leftover_task_dirs(app_dir=str(app)) == 1


def test_a_full_disk_does_not_stop_startup(disks, monkeypatch):
    app, _tmp, _free = disks

    def nothing_usable():
        raise FileNotFoundError("No usable temporary directory found")

    (app / "llm-task-copy-old").mkdir()
    _age(app / "llm-task-copy-old", 48)
    (app / "llm-task-tmp").write_text("cannot be made")
    monkeypatch.setattr(wb.tempfile, "gettempdir", nothing_usable)
    assert wb.use_roomy_temp_dir(str(app)) is None
    assert wb.remove_leftover_task_dirs(app_dir=str(app)) == 1


def test_task_folders_do_not_use_the_apps_pytest_or_git_settings(disks):
    import subprocess  # nosec B404 - fixed argv, list form, no shell
    import sys

    app, _tmp, _free = disks
    (app / "pytest.ini").write_text("[pytest]\naddopts = --no-such-option\n")
    wb._git(str(app), "init", "-q")
    wb.use_roomy_temp_dir(str(app))
    task = tempfile.mkdtemp(prefix="llm-task-clone-")
    (app / "llm-task-tmp" / os.path.basename(task) / "test_x.py").write_text("def test_x(): pass\n")
    ran = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],  # nosec B603 - fixed argv
                         cwd=task, capture_output=True, text=True)
    assert ran.returncode == 0, ran.stdout + ran.stderr
    wb._git(str(app), "rev-parse", "--show-toplevel")  # the app is a repository ...
    with pytest.raises(subprocess.CalledProcessError):  # ... and a task folder is not part of it
        wb._git(task, "rev-parse", "--show-toplevel")


def test_the_app_disk_folder_itself_is_never_a_leftover(disks):
    app, _tmp, _free = disks
    (app / "llm-task-tmp").mkdir()
    _age(app / "llm-task-tmp", 48)
    assert wb.remove_leftover_task_dirs(app_dir=str(app)) == 0
    assert (app / "llm-task-tmp").is_dir()
