"""Keep the app's disk from filling up.

Production 2026-12-23: task folders grew to 25 GB on a 15 GB plan and the host refused
to start the app. The host does not stop writes at the plan's size, so free space as the
system reports it says nothing about the plan: this module measures what the app uses.

Three layers: each run removes its own folder, a regular sweep removes what killed or
failed runs left behind, and a new task is refused while the disk is nearly full.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from packages.config import disk_settings
from runtimes.adapters import workspace_baseline as wb

log = logging.getLogger("qwen-proxy")

APP_DIR = str(Path(__file__).resolve().parent.parent)
ALTARE_LIMIT_MB = 15 * 1024
# New tasks stop here, which leaves room for the ones already running.
STOP_AT = 0.85
MIN_FREE_MB = 500
_CACHE_S = 60.0
_MB = 1024 * 1024

_cache: tuple[float, str, "DiskUse"] | None = None
_measure_lock = threading.Lock()


class DiskFullError(RuntimeError):
    """No room for another task folder, also after cleaning up."""


@dataclass(frozen=True)
class DiskUse:
    """What the app uses, in MB; ``limit_mb`` 0 means the plan's size is unknown."""

    task_mb: int
    app_mb: int
    limit_mb: int
    free_mb: int

    def problem(self) -> str | None:
        """Why no new task may start, or ``None``."""
        budget = disk_settings.task_disk_budget_mb()
        if self.task_mb >= budget:
            return f"task folders use {self.task_mb} MB of the {budget} MB allowed"
        if self.limit_mb and self.app_mb >= self.limit_mb * STOP_AT:
            return f"the app uses {self.app_mb} MB of the {self.limit_mb} MB disk plan"
        if self.free_mb < MIN_FREE_MB:
            return f"only {self.free_mb} MB is free on the disk"
        return None


def folder_mb(path: str) -> int:
    """Disk space used below *path* in MB; links are not followed, hard links count once."""
    total, stack = 0, [path]
    linked: set[tuple[int, int]] = set()
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                        is_dir = entry.is_dir(follow_symlinks=False)
                        if info.st_nlink > 1 and not is_dir:
                            if (info.st_dev, info.st_ino) in linked:
                                continue
                            linked.add((info.st_dev, info.st_ino))
                        total += getattr(info, "st_blocks", 0) * 512 or info.st_size
                        if is_dir:
                            stack.append(entry.path)
                    except OSError:
                        continue  # removed while we looked
        except OSError:
            continue
    return total // _MB


def limit_mb(app_dir: str) -> int:
    """The plan's disk size: the setting, else 15 GB on Altare, else 0 (unknown)."""
    configured = disk_settings.app_disk_limit_mb()
    if configured:
        return configured
    return ALTARE_LIMIT_MB if os.path.isdir(os.path.join(app_dir, ".altare")) else 0


def measure(app_dir: str = APP_DIR, fresh: bool = False) -> DiskUse:
    """Current use, at most a minute old unless *fresh*. Blocking: call it in a thread."""
    with _measure_lock:
        return _measure(app_dir, fresh)


def _measure(app_dir: str, fresh: bool) -> DiskUse:
    global _cache
    if not fresh and _cache and _cache[1] == app_dir and time.monotonic() - _cache[0] < _CACHE_S:
        return _cache[2]
    limit = limit_mb(app_dir)
    use = DiskUse(
        task_mb=sum(folder_mb(path) for path in wb.task_dir_paths(app_dir)),
        app_mb=folder_mb(app_dir) if limit else 0,
        limit_mb=limit,
        free_mb=shutil.disk_usage(app_dir).free // _MB,
    )
    _cache = (time.monotonic(), app_dir, use)
    return use


def largest_folders(app_dir: str = APP_DIR, count: int = 5) -> str:
    """The biggest entries of the app folder, for the log when space runs low."""
    try:
        names = [entry.name for entry in os.scandir(app_dir) if entry.is_dir(follow_symlinks=False)]
    except OSError:
        return "unknown"
    sizes = sorted(((folder_mb(os.path.join(app_dir, name)), name) for name in names), reverse=True)
    return ", ".join(f"{name} {size} MB" for size, name in sizes[:count])


def sweep(app_dir: str = APP_DIR) -> DiskUse:
    """Remove leftover task folders, then measure. Blocking: call it in a thread."""
    wb.remove_leftover_task_dirs(app_dir=app_dir)
    return measure(app_dir, fresh=True)


def require_room(app_dir: str = APP_DIR) -> None:
    """Raise :class:`DiskFullError` when another task folder could fill the disk."""
    if not disk_settings.disk_guard_enabled():
        return
    try:
        if measure(app_dir).problem() is None:
            return
        problem = sweep(app_dir).problem()
    except OSError as exc:
        log.warning("Could not check the disk before a task: %s", exc)
        return
    if problem:
        raise DiskFullError(f"not enough disk space: {problem}")


def health() -> tuple[str, str]:
    """``(pass|warn, detail)`` for the Doctor. Blocking: call it in a thread.

    The Doctor needs no login: while one call measures, the others use the last result
    instead of each holding a thread.
    """
    if _measure_lock.acquire(blocking=False):
        try:
            use = _measure(APP_DIR, fresh=False)
        finally:
            _measure_lock.release()
    elif _cache:
        use = _cache[2]
    else:
        return "pass", "Disk use in MB is being measured."
    if problem := use.problem():
        return "warn", f"New tasks are refused: {problem}."
    app = f"app uses {use.app_mb} of {use.limit_mb} MB, " if use.limit_mb else f"{use.free_mb} MB free, "
    return "pass", f"{app}task folders {use.task_mb} of {disk_settings.task_disk_budget_mb()} MB."


def _alert(problem: str, app_dir: str) -> None:
    """Log it and tell the operator on Telegram."""
    log.error("Disk nearly full: %s. Largest folders: %s", problem, largest_folders(app_dir))
    try:
        from telegram_service import NotificationDispatcher

        NotificationDispatcher().send_manual_notification(
            f"Disk nearly full: {problem}. New tasks are refused until there is room.")
    except Exception as exc:  # noqa: BLE001 - an alert must not stop the cleanup
        log.warning("Disk alert not sent: %s", exc)


async def disk_guard_loop(app_dir: str = APP_DIR) -> None:
    """Clean up at startup and then regularly; alert once each time space runs low."""
    alerted = started = False
    while True:
        try:
            if not started or disk_settings.disk_guard_enabled():
                use = await asyncio.to_thread(sweep, app_dir)
                problem = use.problem()
                if problem and not alerted:
                    await asyncio.to_thread(_alert, problem, app_dir)
                alerted = problem is not None
        except Exception:  # noqa: BLE001 - the loop must outlive its errors
            log.warning("Disk cleanup failed; it runs again later", exc_info=True)
        started = True
        await asyncio.sleep(disk_settings.disk_guard_interval_s())
