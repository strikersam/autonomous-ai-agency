"""tests/test_disk_guard.py — the disk must not fill up with task folders.

Production 2026-12-23: 25 GB of task folders on a 15 GB plan stopped the site.
"""
from __future__ import annotations

import asyncio
import os
import subprocess  # nosec B404 - fixed argv, list form, no shell
import sys
import tempfile
import time
from pathlib import Path

import pytest

from packages import task_dirs
from packages.task_dirs import TaskDir
from runtimes.adapters import workspace_baseline as wb
from services import disk_guard

ROOT = Path(__file__).resolve().parents[1]
needs_locks = pytest.mark.skipif(task_dirs.fcntl is None, reason="folder locks need fcntl")


@pytest.fixture
def app(tmp_path, monkeypatch):
    """An app folder that also holds the temporary folder in use."""
    temp = tmp_path / "llm-task-tmp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setattr(wb, "_usual_temp_dirs", lambda: [str(temp)])
    monkeypatch.setattr(disk_guard, "_cache", None)
    for name in ("DISK_GUARD_ENABLED", "DISK_GUARD_INTERVAL_SEC", "TASK_DISK_BUDGET_MB", "APP_DISK_LIMIT_MB"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _age(path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then))


def _fill(path: Path, mb: int) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "big.bin").write_bytes(b"x" * mb * 1024 * 1024)


@needs_locks
def test_the_folder_of_a_killed_process_goes_and_a_running_one_stays(app):
    code = ("import sys,time; from packages.task_dirs import TaskDir\n"
            "d = TaskDir('llm-task-copy-'); print(d.name, flush=True); time.sleep(60)")
    env = {**os.environ, "PYTHONPATH": str(ROOT), "TMPDIR": tempfile.gettempdir()}
    proc = subprocess.Popen([sys.executable, "-c", code], env=env, cwd=ROOT,  # nosec B603 - fixed argv
                            stdout=subprocess.PIPE, text=True)
    try:
        folder = proc.stdout.readline().strip()
        _age(folder, 3600)
        assert wb.remove_leftover_task_dirs(app_dir=str(app)) == 0
        assert os.path.isdir(folder)
    finally:
        proc.kill()
        proc.communicate()
    assert os.path.isdir(folder)  # nobody cleaned up after the kill
    assert wb.remove_leftover_task_dirs(app_dir=str(app)) == 1
    assert not os.path.exists(folder)


@needs_locks
def test_a_folder_this_process_uses_stays_until_it_is_done(app, monkeypatch):
    folder = TaskDir("llm-task-copy-")
    _age(folder.name, 3600)
    assert wb.remove_leftover_task_dirs(app_dir=str(app)) == 0

    def refuse(*_args, **_kwargs):
        raise OSError("busy")

    with monkeypatch.context() as patch:
        patch.setattr(tempfile.TemporaryDirectory, "cleanup", refuse)
        with pytest.raises(OSError):
            folder.cleanup()
    assert wb.remove_leftover_task_dirs(app_dir=str(app)) == 1  # a failed removal is retried


@needs_locks
def test_a_young_folder_without_a_mark_is_left_alone(app):
    folder = Path(tempfile.mkdtemp(prefix="llm-task-clone-"))
    assert wb.remove_leftover_task_dirs(app_dir=str(app)) == 0
    assert folder.is_dir()


def test_no_file_handles_are_leaked(app):
    before = dict(task_dirs._claims)
    for _ in range(5):
        with TaskDir("llm-task-copy-") as path:
            assert os.path.isdir(path)
    dropped = TaskDir("llm-task-copy-")
    del dropped  # never cleaned up by hand
    assert task_dirs._claims == before


@needs_locks
def test_an_abandoned_worktree_goes_and_git_forgets_it(app, monkeypatch):
    from runtimes.adapters.internal_agent import InternalAgentAdapter

    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    wb._git(str(app), "init", "-q")
    wb._git(str(app), *wb._IDENTITY, "commit", "-q", "--allow-empty", "-m", "x")
    path, tmp = InternalAgentAdapter._create_worktree(str(app), "t1")
    assert tmp is None
    _age(path, 3600)
    assert wb.remove_leftover_task_dirs(app_dir=str(app)) == 0  # in use
    task_dirs.release(path)
    assert wb.remove_leftover_task_dirs(app_dir=str(app)) == 1
    listed = subprocess.run(["git", "worktree", "list"], cwd=app, capture_output=True, text=True)  # nosec
    assert "llm-task-wt-t1" not in listed.stdout


def test_a_task_is_refused_over_the_budget_and_accepted_after_a_cleanup(app, monkeypatch):
    monkeypatch.setattr(disk_guard.disk_settings, "task_disk_budget_mb", lambda: 3)
    used = TaskDir("llm-task-copy-")
    _fill(Path(used.name), 4)
    with pytest.raises(disk_guard.DiskFullError, match="task folders use 4 MB of the 3 MB"):
        disk_guard.require_room(str(app))
    used.cleanup()
    disk_guard.require_room(str(app))

    left = Path(tempfile.mkdtemp(prefix="llm-task-copy-"))
    _fill(left, 4)
    _age(left, 48 * 3600)
    monkeypatch.setattr(disk_guard, "_cache", None)
    disk_guard.require_room(str(app))
    assert not left.exists()


def test_the_plan_size_counts_because_the_host_does_not_stop_writes(app, monkeypatch):
    _fill(app / "data", 9)
    assert disk_guard.measure(str(app), fresh=True).problem() is None  # size unknown
    monkeypatch.setenv("APP_DISK_LIMIT_MB", "10")
    assert "of the 10 MB disk plan" in disk_guard.measure(str(app), fresh=True).problem()
    monkeypatch.setenv("APP_DISK_LIMIT_MB", "0")
    (app / ".altare").mkdir()
    assert disk_guard.limit_mb(str(app)) == 15360


def test_little_free_space_refuses_and_the_switch_turns_it_off(app, monkeypatch):
    monkeypatch.setattr(disk_guard.shutil, "disk_usage",
                        lambda _path: type("Usage", (), {"free": 100 * 1024 * 1024})())
    with pytest.raises(disk_guard.DiskFullError, match="only 100 MB is free"):
        disk_guard.require_room(str(app))
    monkeypatch.setenv("DISK_GUARD_ENABLED", "false")
    disk_guard.require_room(str(app))


def test_a_link_is_not_measured(app, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    _fill(outside, 5)
    (app / "link").symlink_to(outside, target_is_directory=True)
    assert disk_guard.folder_mb(str(app)) < 5


@pytest.mark.asyncio
async def test_a_task_fails_with_the_reason_when_the_disk_is_full(app, monkeypatch):
    from runtimes.adapters.internal_agent import InternalAgentAdapter
    from runtimes.base import RuntimeExecutionError, TaskSpec

    def full(*_args):
        raise disk_guard.DiskFullError("not enough disk space: test")

    monkeypatch.setattr(disk_guard, "require_room", full)
    adapter = InternalAgentAdapter.__new__(InternalAgentAdapter)
    spec = TaskSpec(task_id="t1", instruction="x")
    with pytest.raises(RuntimeExecutionError, match="not enough disk space"):
        await adapter._open_workspace(spec, str(app))
    assert not wb.task_dir_paths(str(app))


@pytest.mark.asyncio
async def test_the_loop_cleans_again_and_alerts_once_per_shortage(app, monkeypatch):
    problems = iter([None, "full", "full", None, "full"])
    alerts, sweeps = [], []

    class Use:
        def __init__(self, problem):
            self._problem = problem

        def problem(self):
            return self._problem

    def sweep(_app_dir):
        sweeps.append(1)
        if len(sweeps) == 2:
            raise OSError("one bad round must not end the loop")
        try:
            return Use(next(problems))
        except StopIteration:
            raise asyncio.CancelledError from None

    monkeypatch.setattr(disk_guard, "sweep", sweep)
    monkeypatch.setattr(disk_guard, "_alert", lambda problem, _app: alerts.append(problem))
    monkeypatch.setattr(disk_guard.disk_settings, "disk_guard_interval_s", lambda: 0)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(disk_guard.disk_guard_loop(str(app)), 10)
    assert alerts == ["full", "full"] and len(sweeps) == 7


def test_dashboard_overrides_take_effect(monkeypatch):
    from packages.config import disk_settings

    monkeypatch.setenv("DISK_GUARD_INTERVAL_SEC", "1")
    assert disk_settings.disk_guard_interval_s() == 60
    monkeypatch.setenv("TASK_DISK_BUDGET_MB", "300")
    assert disk_settings.task_disk_budget_mb() == 300
    monkeypatch.setenv("DISK_GUARD_ENABLED", "false")
    assert disk_settings.disk_guard_enabled() is False


def test_the_doctor_shows_disk_use(client):
    checks = client.get("/api/doctor/public").json()["checks"]
    disk = next(check for check in checks if check["id"] == "disk")
    assert disk["status"] in ("pass", "warn") and "MB" in disk["detail"]


def test_the_alert_really_reaches_the_notifier(app, monkeypatch):
    """The real class: a method that does not exist would only have been logged."""
    from telegram_service import NotificationDispatcher

    sent = []
    monkeypatch.setattr(NotificationDispatcher, "_notify_telegram", lambda _self, text: sent.append(text))
    disk_guard._alert("task folders use 9 MB", str(app))
    assert len(sent) == 1 and "task folders use 9 MB" in sent[0]


def test_hard_links_count_once(app):
    _fill(app / "store", 5)
    for i in range(4):
        os.link(app / "store" / "big.bin", app / f"link{i}")
    assert disk_guard.folder_mb(str(app)) == 5


def test_read_only_folders_are_removed_too(app, monkeypatch):
    left = Path(tempfile.mkdtemp(prefix="llm-task-copy-"))
    inner = left / "ro" / "deeper"
    inner.mkdir(parents=True)
    (inner / "file").write_text("x", encoding="utf-8")
    outside = app / "outside"
    outside.mkdir(mode=0o500)
    (left / "link").symlink_to(outside, target_is_directory=True)
    for folder in (inner, inner.parent):
        folder.chmod(0o500)
    _age(left, 48 * 3600)
    if os.geteuid() == 0:  # root ignores modes: refuse the way a normal account would
        real = wb.shutil.rmtree

        def rmtree(path, *args, **kwargs):
            if any(not d.is_symlink() and d.is_dir() and not d.stat().st_mode & 0o200 for d in Path(path).rglob("*")):
                raise PermissionError(13, "Permission denied")
            real(path, *args, **kwargs)

        monkeypatch.setattr(wb.shutil, "rmtree", rmtree)
    assert wb.remove_leftover_task_dirs(app_dir=str(app)) == 1
    assert not left.exists() and outside.stat().st_mode & 0o777 == 0o500


def test_the_doctor_does_not_queue_behind_a_measurement(app, monkeypatch):
    monkeypatch.setattr(disk_guard, "APP_DIR", str(app))
    disk_guard.health()
    with disk_guard._measure_lock:
        assert "MB" in disk_guard.health()[1]  # answers from the last result
        monkeypatch.setattr(disk_guard, "_cache", None)
        assert disk_guard.health() == ("pass", "Disk use in MB is being measured.")


def _worktree_repo(app, monkeypatch):
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(disk_guard, "require_room", lambda *_a: None)
    repo = app / "repo"
    repo.mkdir()
    wb._git(str(repo), "init", "-q")
    wb._git(str(repo), *wb._IDENTITY, "commit", "-q", "--allow-empty", "-m", "x")
    return repo


def _assert_nothing_left(app):
    assert wb.task_dir_paths(str(app)) == []
    assert not [path for path in task_dirs._claims if "llm-task-wt-" in path]


@pytest.mark.asyncio
async def test_a_run_cancelled_while_its_folder_is_made_leaves_nothing(app, monkeypatch):
    from runtimes.adapters.internal_agent import InternalAgentAdapter
    from runtimes.base import TaskSpec

    repo = _worktree_repo(app, monkeypatch)
    make, begun = InternalAgentAdapter._create_worktree, []

    def slow(*args):
        begun.append(1)
        time.sleep(0.3)
        return make(*args)

    monkeypatch.setattr(InternalAgentAdapter, "_create_worktree", staticmethod(slow))
    adapter = InternalAgentAdapter({"workspace_root": str(repo)})
    run = asyncio.create_task(adapter.execute(TaskSpec(task_id="c1", instruction="x", workspace_path=str(repo))))
    while not begun:
        await asyncio.sleep(0.01)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    await asyncio.sleep(1)  # the thread goes on after the cancel
    _assert_nothing_left(app)


@pytest.mark.asyncio
async def test_a_failed_run_leaves_a_retrys_folder_alone(app, monkeypatch):
    """Both use one name: the retry may start while the first run still closes its sandbox."""
    from runtimes.adapters import internal_agent
    from runtimes.base import RuntimeExecutionError, TaskSpec

    async def fail(self, *args, **kwargs):
        raise ValueError("the run failed")

    repo = _worktree_repo(app, monkeypatch)
    remove, removals = internal_agent.InternalAgentAdapter._remove_worktree, []

    def remove_then_retry(workspace, path, tmp):
        remove(workspace, path, tmp)
        removals.append(path)
        os.makedirs(path)

    monkeypatch.setattr(internal_agent.AgentRunner, "run", fail)
    monkeypatch.setattr(internal_agent.InternalAgentAdapter, "_remove_worktree", staticmethod(remove_then_retry))
    adapter = internal_agent.InternalAgentAdapter({"workspace_root": str(repo)})
    with pytest.raises(RuntimeExecutionError):
        await adapter.execute(TaskSpec(task_id="c4", instruction="x", workspace_path=str(repo)))
    assert len(removals) == 1 and os.path.isdir(removals[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["seed_spec", "persist_spec"])
async def test_an_error_before_or_after_the_run_leaves_nothing(app, monkeypatch, where):
    from runtimes.adapters import internal_agent
    from runtimes.base import TaskSpec

    async def fake_run(self, *args, **kwargs):
        return {"steps": [], "report": "a report of more than twenty letters", "commits": [],
                "pr_url": None, "judge": {"verdict": "APPROVED"}}

    def fail(*_args):
        raise OSError("disk full")

    repo = _worktree_repo(app, monkeypatch)
    monkeypatch.setattr(internal_agent.AgentRunner, "run", fake_run)
    monkeypatch.setattr(internal_agent, where, fail)
    adapter = internal_agent.InternalAgentAdapter({"workspace_root": str(repo)})
    with pytest.raises(OSError, match="disk full"):
        await adapter.execute(TaskSpec(task_id="c2", instruction="x", workspace_path=str(repo)))
    _assert_nothing_left(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_a_cancel_while_the_removal_waits_for_a_thread_leaves_nothing(app, monkeypatch, fails):
    from concurrent.futures import ThreadPoolExecutor

    from runtimes.adapters import internal_agent
    from runtimes.base import TaskSpec

    async def fake_run(self, *args, **kwargs):
        if fails:
            raise ValueError("the run failed")
        return {"steps": [], "report": "a report of more than twenty letters", "commits": [],
                "pr_url": None, "judge": {"verdict": "APPROVED"}}

    loop, queued = asyncio.get_running_loop(), asyncio.Event()

    def persist(*_args):  # the only thread is busy when the removal is queued
        loop.call_soon_threadsafe(lambda: (loop.run_in_executor(None, time.sleep, 0.5), queued.set()))
        time.sleep(0.1)

    repo = _worktree_repo(app, monkeypatch)
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    monkeypatch.setattr(internal_agent.AgentRunner, "run", fake_run)
    monkeypatch.setattr(internal_agent, "persist_spec", persist)
    adapter = internal_agent.InternalAgentAdapter({"workspace_root": str(repo)})
    run = asyncio.create_task(adapter.execute(TaskSpec(task_id="c5", instruction="x", workspace_path=str(repo))))
    await queued.wait()
    await asyncio.sleep(0.3)
    run.cancel()
    await asyncio.wait([run], timeout=10)
    assert run.done()
    _assert_nothing_left(app)


@needs_locks
def test_a_removed_worktree_gives_its_mark_back(app, monkeypatch):
    from runtimes.adapters.internal_agent import InternalAgentAdapter

    repo = _worktree_repo(app, monkeypatch)
    path, tmp = InternalAgentAdapter._create_worktree(str(repo), "c3")
    assert path in task_dirs._claims
    InternalAgentAdapter._remove_worktree(str(repo), path, tmp)
    _assert_nothing_left(app)
