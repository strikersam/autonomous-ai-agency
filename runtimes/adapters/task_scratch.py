"""Remove the private task copies a killed process left behind.

Production 2026-12-23: on Altare the temp folder is the app folder, a deploy kills
running tasks, and each new copy took in the older ones. The total tripled per
interrupted task until the disk was over its limit and the host stopped the app.

A task may run for a day, so age alone says nothing. The process that made a copy
claims it with :func:`hold` and keeps its time stamp fresh until the folder is gone;
only a folder that nobody has refreshed for ``MIN_AGE_S`` is a leftover.
"""
from __future__ import annotations

import logging
import os
import shutil
import stat
import tempfile
import threading
import time
from typing import Any, Callable

log = logging.getLogger("qwen-proxy")

# The folders ``InternalAgentAdapter`` and ``clone_repo_workspace`` make.
COPY_PREFIXES = ("llm-task-wt-", "llm-task-copy-", "llm-task-clone-")
MIN_AGE_S = 2 * 3600.0
BEAT_S = 600.0

_lock = threading.Lock()
_held: set[str] = set()
_beating = False


def _key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def hold(path: str) -> None:
    """Claim *path* for a running task until the folder is deleted."""
    global _beating
    with _lock:
        _held.add(_key(path))
        if _beating:
            return
        _beating = True
    threading.Thread(target=_beat_forever, name="task-copy-heartbeat", daemon=True).start()


def _beat_forever() -> None:
    while True:
        time.sleep(BEAT_S)
        refresh_held()


def refresh_held() -> None:
    """Show other processes that this one's copies are in use; forget deleted ones."""
    with _lock:
        paths = list(_held)
    for path in paths:
        try:
            os.utime(path)
        except FileNotFoundError:
            with _lock:
                _held.discard(path)
        except OSError as exc:
            log.warning("Task copy %s: time stamp not refreshed: %s", os.path.basename(path), exc)


def _is_leftover(entry: os.DirEntry[str], cutoff: float) -> bool:
    """True for a task copy nobody claims or has refreshed since *cutoff*. Links never are."""
    if not entry.name.startswith(COPY_PREFIXES) or not entry.is_dir(follow_symlinks=False):
        return False
    with _lock:
        if _key(entry.path) in _held:
            return False
    # ctime too: copytree gives a new copy the old mtime of its source.
    info = os.lstat(entry.path)
    return max(info.st_mtime, info.st_ctime) < cutoff


def _retry_writable(func: Callable[..., Any], path: str, exc: BaseException) -> None:
    """Git's object files are read-only, which stops a delete on Windows."""
    if not isinstance(exc, PermissionError) or func not in (os.unlink, os.rmdir):
        raise exc
    os.chmod(path, stat.S_IRWXU)
    func(path)


def sweep_leftover_copies() -> list[str]:
    """Delete the task copies of processes that are gone; return the names removed."""
    cutoff = time.time() - MIN_AGE_S
    removed: list[str] = []
    failed: list[str] = []
    try:
        with os.scandir(tempfile.gettempdir()) as entries:
            found = list(entries)
    except OSError as exc:
        log.warning("Leftover task copies: cannot list the temp folder: %s", exc)
        return removed
    for entry in found:
        try:
            if _is_leftover(entry, cutoff):
                shutil.rmtree(entry.path, onexc=_retry_writable)
                removed.append(entry.name)
        except OSError as exc:
            failed.append(f"{entry.name}: {exc}")
    if removed:
        log.info("Removed %d leftover task copies", len(removed))
    if failed:
        log.warning("%d leftover task copies could not be removed, first: %s", len(failed), failed[0])
    return removed
