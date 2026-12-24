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

from packages import task_dirs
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
    task_dirs.claim(str(app_dir / "llm-task-copy-running-xyz"))
    _age(app_dir / "llm-task-copy-running-xyz", 23)  # a task may run for 24 h
    (app_dir / "llm-task-copy-notes.txt").write_text("a file, not a folder")
    _age(app_dir / "llm-task-copy-notes.txt", 48)
    _age(app_dir / "tasks", 48)

    try:
        assert wb.remove_leftover_task_dirs() == 7
    finally:
        task_dirs.release(str(app_dir / "llm-task-copy-running-xyz"))
    left = set(os.listdir(app_dir))
    assert {"app.py", "tasks", ".venv", "llm-task-copy-running-xyz", "llm-task-copy-notes.txt"} <= left
    assert not left & set(LEFTOVERS)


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
    """Another name would leak on Altare and be copied into tasks; TaskDir also marks it as in use."""
    import re
    from pathlib import Path

    root = Path(wb.__file__).resolve().parents[2]
    call = re.compile(r"(?:mkdtemp|TemporaryDirectory|TaskDir)\((?:f?\"([^\"]*)\")?")
    bad = [
        f"{path.relative_to(root)}: {match.group(0)}"
        for folder in ("agent", "agents", "backend", "packages", "runtimes", "services", "tasks", "workspace")
        for path in (root / folder).rglob("*.py")
        if path != Path(task_dirs.__file__)  # defines TaskDir
        for match in call.finditer(path.read_text(encoding="utf-8"))
        if not match.group(0).startswith("TaskDir(")
        or not (match.group(1) or "").startswith(("llm-task-", "task-resume-"))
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
    monkeypatch.setenv("TMPDIR", str(tmp))
    monkeypatch.setattr(wb, "_replaced_temp_dirs", [])
    monkeypatch.setattr(wb, "_usual_temp_dirs", lambda: [str(tmp)])
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", "/unset-after-the-test")
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES")
    return app, tmp, free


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


@pytest.mark.parametrize("ceiling", [None, "", "/somewhere/else"])
def test_task_folders_do_not_use_the_apps_pytest_or_git_settings(disks, monkeypatch, ceiling):
    import subprocess  # nosec B404 - fixed argv, list form, no shell
    import sys

    app, _tmp, _free = disks
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    if ceiling is not None:
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", ceiling)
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


def test_a_folder_that_takes_no_new_files_is_not_used(disks, monkeypatch):
    app, tmp, _free = disks
    (app / "llm-task-tmp").mkdir()
    (app / "llm-task-tmp" / "pytest.ini").write_text("[pytest]\n")  # an existing file stays writable

    def no_new_files(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(wb.tempfile, "TemporaryFile", no_new_files)
    assert wb.use_roomy_temp_dir(str(app)) == str(tmp)


def test_a_full_temp_folder_that_python_skipped_is_still_cleared(disks, monkeypatch):
    app, tmp, _free = disks
    (tmp / "llm-task-copy-old").mkdir()
    _age(tmp / "llm-task-copy-old", 48)
    monkeypatch.setattr(tempfile, "tempdir", str(app))  # Python's choice when tmp is full
    wb.use_roomy_temp_dir(str(app))
    assert wb.remove_leftover_task_dirs(app_dir=str(app)) == 1


def test_python_still_tells_us_where_it_looks_for_a_temp_folder():
    assert tempfile._candidate_tempdir_list()


def test_app_startup_clears_the_apps_own_folder_wherever_it_is_started_from(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from backend import server

    cleaned = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(wb, "remove_leftover_task_dirs", lambda **kwargs: cleaned.append(kwargs["app_dir"]))
    with TestClient(server.app):
        deadline = time.time() + 10
        while not cleaned and time.time() < deadline:
            time.sleep(0.05)
    assert cleaned == [os.path.dirname(os.path.dirname(os.path.realpath(server.__file__)))]
