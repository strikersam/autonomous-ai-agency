"""Task copies must not swallow each other, and leftovers must be removed."""
from __future__ import annotations

import os
import tempfile
import time
from types import SimpleNamespace

import pytest

from runtimes.adapters import task_scratch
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


def test_only_old_task_folders_are_removed(app_is_temp, monkeypatch):
    for name in ("llm-task-copy-a-1", "llm-task-clone-b-2", "llm-task-wt-c", "task-resume-d"):
        (app_is_temp / name / "sub").mkdir(parents=True)
    (app_is_temp / "llm-task-copy-notes.txt").write_text("a file, not a copy")
    (app_is_temp / "llm-tasks").mkdir()
    assert task_scratch.sweep_leftover_copies() == []
    _later(monkeypatch, task_scratch.MIN_AGE_S + 60)
    assert len(task_scratch.sweep_leftover_copies()) == 4
    assert {p.name for p in app_is_temp.iterdir()} == {
        "pkg", ".venv", "llm-task-copy-notes.txt", "llm-tasks"}


def test_a_new_copy_of_an_old_folder_is_not_a_leftover(app_is_temp):
    """``copytree`` copies the source's old mtime onto the new folder."""
    fresh = app_is_temp / "llm-task-copy-new-1"
    fresh.mkdir()
    os.utime(fresh, (1, 1))
    assert task_scratch.sweep_leftover_copies() == []
    assert fresh.is_dir()


def test_a_long_task_limit_keeps_copies_longer(app_is_temp, monkeypatch):
    (app_is_temp / "llm-task-copy-a-1").mkdir()
    _later(monkeypatch, 3 * 3600)
    assert task_scratch.sweep_leftover_copies(run_limit_s=2 * 3600) == []
    assert task_scratch.sweep_leftover_copies(run_limit_s=3600) == ["llm-task-copy-a-1"]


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
async def test_the_dispatcher_passes_its_task_limit_and_survives_an_error(monkeypatch):
    seen = []

    def boom(limit):
        seen.append(limit)
        raise RuntimeError("disk")

    monkeypatch.setattr(task_scratch, "sweep_leftover_copies", boom)
    owner = SimpleNamespace(coordinator=SimpleNamespace(execution_timeout_s=3600))
    await dispatcher_module.TaskDispatcher._sweep_task_copies(owner)
    assert seen == [3600.0]
