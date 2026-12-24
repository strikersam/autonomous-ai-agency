"""Tasks need a temporary folder with room for a copy of the app.

Production 2026-12-23: Altare's /tmp was too small, so every task failed with "No space
left on device", reported as "could not make a private copy of the workspace".
"""
from __future__ import annotations

import os
import subprocess  # nosec B404
import sys
import tempfile
from types import SimpleNamespace

import pytest

from runtimes.adapters import workspace_baseline as wb

GIB = 1024 ** 3


@pytest.fixture
def disks(tmp_path, monkeypatch):
    """A temp folder and an app folder on disks whose free space the test sets."""
    small, app = tmp_path / "small", tmp_path / "app"
    small.mkdir()
    app.mkdir()
    (app / "app.py").write_text("x = 1\n")
    monkeypatch.setenv("TMPDIR", str(small))
    monkeypatch.setattr(wb, "_replaced_temp_dirs", [])
    free = {str(small): GIB // 10, str(app): 14 * GIB}
    monkeypatch.setattr(tempfile, "tempdir", str(small))
    monkeypatch.setattr(wb.shutil, "disk_usage", lambda path: SimpleNamespace(free=free[str(path)]))
    return SimpleNamespace(small=str(small), app=str(app), free=free)


def test_a_small_temp_folder_moves_to_the_apps_disk(disks):
    target = os.path.join(disks.app, wb.APP_TEMP_DIR)
    assert wb.use_roomy_temp_dir(disks.app) == target
    with tempfile.TemporaryDirectory(prefix="llm-task-copy-") as copy:
        assert os.path.dirname(copy) == target


def test_child_processes_use_it_too_and_the_old_one_is_still_cleaned(disks):
    target = wb.use_roomy_temp_dir(disks.app)
    seen = subprocess.run([sys.executable, "-c", "import tempfile; print(tempfile.gettempdir())"],  # nosec B603
                          capture_output=True, text=True, check=True, timeout=60).stdout.strip()
    assert os.path.realpath(seen) == os.path.realpath(target)
    assert wb._replaced_temp_dirs == [disks.small]


def test_the_worker_chooses_the_folder_before_it_starts_the_services():
    import inspect

    import worker_main

    source = inspect.getsource(worker_main._main)
    assert source.index("use_roomy_temp_dir(") < source.index("await start_background_services(")


def test_a_task_copy_is_made_there_and_leaves_the_temp_folder_out(disks):
    from runtimes.adapters.internal_agent import InternalAgentAdapter

    wb.use_roomy_temp_dir(disks.app)
    first, tmp1 = InternalAgentAdapter._create_worktree(disks.app, "t1")
    second, tmp2 = InternalAgentAdapter._create_worktree(disks.app, "t2")
    try:
        assert os.path.dirname(second) == os.path.join(disks.app, wb.APP_TEMP_DIR)
        for path in (first, second):
            assert [n for n in os.listdir(path) if n != ".git"] == ["app.py"]
    finally:
        tmp1.cleanup()
        tmp2.cleanup()


def test_pythons_own_fallback_to_the_app_folder_is_replaced(disks, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", disks.app)
    assert wb.use_roomy_temp_dir(disks.app) == os.path.join(disks.app, wb.APP_TEMP_DIR)


@pytest.mark.parametrize("small_free, app_free", [(3 * GIB, 14 * GIB), (GIB, GIB // 2), (GIB, GIB)])
def test_a_good_enough_temp_folder_is_kept(disks, small_free, app_free):
    disks.free.update({disks.small: small_free, disks.app: app_free})
    assert wb.use_roomy_temp_dir(disks.app) == disks.small
    assert tempfile.gettempdir() == disks.small
    assert not os.path.exists(os.path.join(disks.app, wb.APP_TEMP_DIR))


def test_an_unusable_app_folder_keeps_the_usual_one(disks):
    with open(os.path.join(disks.app, wb.APP_TEMP_DIR), "w", encoding="utf-8"):
        pass  # a file where the folder should be
    assert wb.use_roomy_temp_dir(disks.app) == disks.small


def test_the_backend_chooses_the_folder_before_it_starts_the_services():
    import inspect

    from backend import server

    source = inspect.getsource(server.lifespan)
    assert source.index("use_roomy_temp_dir(") < source.index("            start_background_services(")
