"""Task copies must not swallow each other, and leftovers must be removed."""
from __future__ import annotations

import os
import stat
import subprocess  # nosec B404
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest

from runtimes.adapters import delivery, task_scratch
from runtimes.adapters.internal_agent import InternalAgentAdapter
from tasks import dispatcher as dispatcher_module


@pytest.fixture
def app_is_temp(tmp_path, monkeypatch):
    """Altare's layout: the temp folder is the app folder."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("x = 1\n")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "big.so").write_text("x")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(task_scratch, "_held", set())
    monkeypatch.setattr(task_scratch, "_beating", True)  # no background thread
    return tmp_path


def test_a_copy_leaves_out_other_copies_and_the_environment(app_is_temp):
    made = [InternalAgentAdapter._create_worktree(str(app_is_temp), f"t{i}") for i in range(4)]
    try:
        for path, _tmp in made:
            names = set(os.listdir(path)) - {".git"}
            assert names == {"pkg"}
            assert os.path.isfile(os.path.join(path, "pkg", "a.py"))
    finally:
        for _path, tmp in made:
            tmp.cleanup()


def _later(monkeypatch, seconds: float) -> None:
    real = time.time()
    monkeypatch.setattr(task_scratch, "time", SimpleNamespace(time=lambda: real + seconds))


def test_only_old_task_copies_are_removed(app_is_temp, monkeypatch):
    for name in ("llm-task-copy-a-1", "llm-task-clone-b-2", "llm-task-wt-c"):
        (app_is_temp / name / "sub").mkdir(parents=True)
    (app_is_temp / "llm-task-copy-notes.txt").write_text("a file, not a copy")
    (app_is_temp / "llm-tasks").mkdir()
    assert task_scratch.sweep_leftover_copies() == []
    _later(monkeypatch, task_scratch.MIN_AGE_S + 60)
    assert len(task_scratch.sweep_leftover_copies()) == 3
    assert {p.name for p in app_is_temp.iterdir()} == {
        "pkg", ".venv", "llm-task-copy-notes.txt", "llm-tasks"}


def test_a_running_tasks_copy_is_kept_however_long_it_runs(app_is_temp, monkeypatch):
    path, tmp = InternalAgentAdapter._create_worktree(str(app_is_temp), "long")
    try:
        _later(monkeypatch, 24 * 3600)
        assert task_scratch.sweep_leftover_copies() == []
        assert os.path.isfile(os.path.join(path, "pkg", "a.py"))
    finally:
        tmp.cleanup()


@pytest.mark.anyio
async def test_a_running_tasks_clone_is_kept(app_is_temp, monkeypatch):
    async def cloned(*_args, **_kwargs):
        return 0, ""

    monkeypatch.setattr(delivery, "_git", cloned)
    tmp = await delivery.clone_repo_workspace("https://github.com/o/r", "main", "", "long")
    try:
        _later(monkeypatch, 24 * 3600)
        assert task_scratch.sweep_leftover_copies() == []
        assert os.path.isdir(tmp.name)
    finally:
        tmp.cleanup()


def test_a_running_tasks_git_worktree_is_kept(app_is_temp, monkeypatch):
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "-c", "core.hooksPath=/dev/null"]
    for args in (["init", "-q"], ["add", "pkg"], ["commit", "-q", "-m", "x"]):
        subprocess.run([*git, *args], cwd=app_is_temp, check=True, capture_output=True)  # nosec B603 - constant git argv
    path, tmp = InternalAgentAdapter._create_worktree(str(app_is_temp), "long")
    assert tmp is None and os.path.basename(path).startswith("llm-task-wt-long-")
    _later(monkeypatch, 24 * 3600)
    assert task_scratch.sweep_leftover_copies() == []

    again, tmp = InternalAgentAdapter._create_worktree(str(app_is_temp), "long")
    assert tmp is None and again != path, "a second attempt must not get the first one's folder"
    InternalAgentAdapter._remove_worktree(str(app_is_temp), path, tmp)
    assert os.path.isfile(os.path.join(again, "pkg", "a.py"))
    task_scratch._held.clear()  # its process was killed
    assert task_scratch.sweep_leftover_copies() == [os.path.basename(again)]


def test_another_process_sees_the_heartbeat_and_a_deleted_copy_is_forgotten(app_is_temp, monkeypatch):
    kept, gone = app_is_temp / "llm-task-copy-a-1", app_is_temp / "llm-task-copy-b-1"
    for folder in (kept, gone):
        folder.mkdir()
        task_scratch.hold(str(folder))
    gone.rmdir()
    os.utime(kept, (1, 1))
    task_scratch.refresh_held()
    assert os.lstat(kept).st_mtime > 1000
    assert len(task_scratch._held) == 1


def test_a_new_copy_of_an_old_folder_is_not_a_leftover(app_is_temp):
    """``copytree`` copies the source's old mtime onto the new folder."""
    fresh = app_is_temp / "llm-task-copy-new-1"
    fresh.mkdir()
    os.utime(fresh, (1, 1))
    assert task_scratch.sweep_leftover_copies() == []
    assert fresh.is_dir()


def test_a_leftover_with_read_only_git_files_is_removed(app_is_temp, monkeypatch):
    objects = app_is_temp / "llm-task-copy-a-1" / ".git" / "objects"
    objects.mkdir(parents=True)
    (objects / "ab").write_text("x")
    os.chmod(objects / "ab", stat.S_IREAD)
    _later(monkeypatch, task_scratch.MIN_AGE_S + 60)
    assert task_scratch.sweep_leftover_copies() == ["llm-task-copy-a-1"]


def test_a_refused_delete_never_changes_what_a_link_points_to(app_is_temp, monkeypatch):
    changed = []
    monkeypatch.setattr(task_scratch.os, "chmod", lambda path, _mode: changed.append(path))
    monkeypatch.setattr(task_scratch.os.path, "islink", lambda _path: True)
    with pytest.raises(PermissionError):
        task_scratch._retry_writable(os.unlink, str(app_is_temp / "link"), PermissionError())
    assert changed == []


_OTHER_PROCESS = """
import sys, tempfile, time
from types import SimpleNamespace
from runtimes.adapters import task_scratch
tempfile.tempdir = sys.argv[1]
later = time.time() + 26 * 3600
task_scratch.time = SimpleNamespace(time=lambda: later)
print(",".join(task_scratch.sweep_leftover_copies()))
"""


def test_another_process_keeps_a_copy_whose_heartbeat_could_not_start(app_is_temp, monkeypatch):
    def no_thread(**_kwargs):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(task_scratch, "_beating", False)
    monkeypatch.setattr(task_scratch, "threading", SimpleNamespace(Thread=no_thread))
    path, tmp = InternalAgentAdapter._create_worktree(str(app_is_temp), "long")
    (app_is_temp / "llm-task-copy-killed-1").mkdir()
    try:
        done = subprocess.run(  # nosec B603 - this interpreter, constant script
            [sys.executable, "-c", _OTHER_PROCESS, str(app_is_temp)],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            capture_output=True, text=True, timeout=60, check=True)
        assert done.stdout.split() == ["llm-task-copy-killed-1"]
        assert os.path.isfile(os.path.join(path, "pkg", "a.py"))
    finally:
        tmp.cleanup()


def test_a_keep_file_holds_for_a_week_and_then_goes(app_is_temp, monkeypatch):
    copy = app_is_temp / "llm-task-copy-a-1"
    copy.mkdir()
    task_scratch._write_keep_file(str(copy))
    _later(monkeypatch, 6 * 24 * 3600)
    assert task_scratch.sweep_leftover_copies() == []
    _later(monkeypatch, 8 * 24 * 3600)
    assert task_scratch.sweep_leftover_copies() == [copy.name]
    assert not list(app_is_temp.glob("*.keep"))


def test_a_copy_is_made_when_no_heartbeat_thread_can_start(app_is_temp, monkeypatch):
    def no_thread(**_kwargs):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(task_scratch, "_beating", False)
    monkeypatch.setattr(task_scratch, "threading", SimpleNamespace(Thread=no_thread))
    task_scratch.hold(str(app_is_temp / "llm-task-copy-a-1"))
    assert len(task_scratch._held) == 1 and task_scratch._beating is False


def test_a_link_is_not_followed(app_is_temp, tmp_path_factory, monkeypatch):
    outside = tmp_path_factory.mktemp("outside")
    (outside / "keep.txt").write_text("keep")
    try:
        os.symlink(outside, app_is_temp / "llm-task-copy-link", target_is_directory=True)
    except OSError:
        pytest.skip("links are not allowed here")
    _later(monkeypatch, task_scratch.MIN_AGE_S + 60)
    assert task_scratch.sweep_leftover_copies() == []
    assert (outside / "keep.txt").exists()


@pytest.mark.anyio
async def test_the_dispatcher_sweeps_hourly_and_survives_an_error(monkeypatch):
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("disk")

    now = [10_000.0]
    monkeypatch.setattr(task_scratch, "sweep_leftover_copies", boom)
    monkeypatch.setattr(dispatcher_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    owner = SimpleNamespace(_copies_swept_at=float("-inf"))
    for step, expected in ((0, 1), (3500, 1), (200, 2)):
        now[0] += step
        await dispatcher_module.TaskDispatcher._sweep_task_copies(owner)
        assert len(calls) == expected
