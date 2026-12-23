"""runtimes/tracking.py — in-flight execution tracking for runtime adapters.

Gives every ``RuntimeAdapter`` a default ``cancel`` / ``status`` / ``list_artifacts``:
the adapter's ``execute`` is wrapped (see ``RuntimeAdapter.__init_subclass__``) so the
asyncio task running it, the subprocess it spawned (registered through
``RuntimeAdapter.track_process``) and its workspace are known per ``task_id``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import stat
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("qwen-proxy")

CANCEL_GRACE_SEC = 5.0
MAX_ARTIFACTS = 200
MAX_ARTIFACT_FILE_BYTES = 10 * 1024 * 1024
_SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv"})
_MAX_REMEMBERED = 256

# Windows has no SIGKILL; there terminate() already ends the process outright.
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)


@dataclass
class RuntimeTaskStatus:
    """Where one task stands on a runtime: running, finished, cancelled or unknown."""

    task_id: str
    state: str = "unknown"
    started_at: float | None = None
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"task_id": self.task_id, "state": self.state,
                "started_at": self.started_at, "detail": self.detail}


@dataclass
class RuntimeArtifact:
    """One file a runtime produced for a task."""

    name: str
    path: str | None = None
    uri: str | None = None
    size: int = 0


@dataclass
class _Entry:
    task_id: str
    started_at: float
    task: asyncio.Task[Any] | None
    output_dir: Path | None = None
    changed_only: bool = False
    process: Any = None
    state: str = "running"
    detail: str = ""
    cancel_requested: bool = False


async def spawn_process(*cmd: str, **kwargs: Any) -> asyncio.subprocess.Process:
    """``create_subprocess_exec`` in its own session so cancel can stop the whole tree.

    Every adapter subprocess must be spawned here (guarded by
    ``tests/test_runtime_spawn_tracking.py``) and registered with
    ``RuntimeAdapter.track_process`` when it serves a task.

    Known limit: cancel signals the process group, so a descendant that calls
    ``setsid`` (or otherwise leaves the group) escapes it and keeps running.
    """
    kwargs.setdefault("start_new_session", True)
    proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
    if kwargs["start_new_session"] and hasattr(os, "killpg") and isinstance(
            proc, asyncio.subprocess.Process):
        # Its pid names the group. Noted now: once the leader is reaped, the group cannot
        # be looked up any more, although its other members may still be running.
        proc.owns_group = True  # type: ignore[attr-defined]
    return proc


def _leads_own_group(proc: Any) -> bool:
    """True when *proc* is a process group leader other than ours (``spawn_process``)."""
    pid = getattr(proc, "pid", None)
    if not hasattr(os, "getpgid"):  # Windows has no process groups
        return False
    try:
        return isinstance(pid, int) and pid > 1 and os.getpgid(pid) == pid \
            and pid != os.getpgrp()
    except ProcessLookupError:
        return False


def _signal_tree(proc: Any, sig: int, group: bool) -> None:
    """Signal the whole group when *group*, else only *proc*. May raise ProcessLookupError."""
    if group:
        os.killpg(proc.pid, sig)  # the group outlives its reaped leader while members live
    elif sig == _SIGKILL:
        proc.kill()
    else:
        proc.terminate()


async def terminate_process(proc: Any, grace: float) -> None:
    """SIGTERM *proc*'s process group, then SIGKILL after *grace* seconds. Never raises."""
    if proc is None:
        return
    group = getattr(proc, "owns_group", None) is True or _leads_own_group(proc)
    if getattr(proc, "returncode", None) is not None and not group:
        return
    try:
        _signal_tree(proc, signal.SIGTERM, group)
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace)
        except asyncio.TimeoutError:
            log.warning("runtime process %s ignored SIGTERM for %.1fs; killing", proc.pid, grace)
        if group or proc.returncode is None:
            _signal_tree(proc, _SIGKILL, group)  # also reaps grandchildren
        await proc.wait()
    except ProcessLookupError:
        pass
    except Exception as exc:  # noqa: BLE001 — cleanup must not mask the caller's outcome
        log.warning("runtime process cleanup failed: %s", exc)


def _scan(root: Path, since_ns: int | None = None) -> list[RuntimeArtifact]:
    """Regular files under *root* (symlinks skipped), capped at ``MAX_ARTIFACTS``.

    With *since_ns* only files modified at or after it are listed, so a workspace-root
    output dir yields what the run wrote rather than the whole repo.
    """
    found: list[RuntimeArtifact] = []
    base = root.resolve()
    for dirpath, dirs, files in os.walk(base, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        for fname in sorted(files):
            p = Path(dirpath, fname)
            try:
                st = p.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_ARTIFACT_FILE_BYTES:
                continue
            if since_ns is not None and st.st_mtime_ns < since_ns:
                continue
            found.append(RuntimeArtifact(name=str(p.relative_to(base)), path=str(p),
                                         size=st.st_size))
            if len(found) >= MAX_ARTIFACTS:
                return found
    return found


class ExecutionTracker:
    """Per adapter record of running and recently finished tasks."""

    def __init__(self) -> None:
        self._live: dict[str, _Entry] = {}
        self._done: OrderedDict[str, _Entry] = OrderedDict()

    def begin(self, task_id: str, output_dir: Path | None,
              changed_only: bool = False) -> _Entry | None:
        """Register the running ``execute``; ``None`` if this task is already tracked."""
        if task_id in self._live:
            return None
        entry = _Entry(task_id, time.time(), asyncio.current_task(), output_dir,
                       changed_only)
        self._live[task_id] = entry
        return entry

    def end(self, entry: _Entry, state: str, detail: str = "") -> None:
        """Move the entry to the finished set with its final state."""
        entry.state = "cancelled" if (entry.cancel_requested or state == "cancelled") else state
        entry.detail = detail or entry.detail
        entry.process = None
        self._live.pop(entry.task_id, None)
        self._done[entry.task_id] = entry
        while len(self._done) > _MAX_REMEMBERED:
            self._done.popitem(last=False)

    def attach_process(self, task_id: str, proc: Any) -> None:
        """Remember the subprocess running *task_id* so cancel can stop it."""
        entry = self._live.get(task_id)
        if entry is not None:
            entry.process = proc

    def status(self, task_id: str) -> RuntimeTaskStatus:
        """Status of *task_id*; ``unknown`` when this adapter never ran it."""
        entry = self._live.get(task_id) or self._done.get(task_id)
        if entry is None:
            return RuntimeTaskStatus(task_id=task_id)
        return RuntimeTaskStatus(task_id, entry.state, entry.started_at, entry.detail)

    async def cancel(self, task_id: str, grace: float = CANCEL_GRACE_SEC) -> bool:
        """Stop the in-flight run of *task_id*. True when something was running."""
        entry = self._live.get(task_id)
        if entry is None:
            return False
        entry.cancel_requested = True
        entry.state = "cancelled"
        await terminate_process(entry.process, grace)
        if entry.task is not None and entry.task is not asyncio.current_task() \
                and not entry.task.done():
            entry.task.cancel()
        return True

    async def artifacts(self, task_id: str) -> list[RuntimeArtifact]:
        """Files in the task's declared output dir; ``[]`` when none was declared."""
        entry = self._live.get(task_id) or self._done.get(task_id)
        if entry is None or entry.output_dir is None or not entry.output_dir.is_dir():
            return []
        since = int(entry.started_at * 1e9) - 1_000_000_000 if entry.changed_only else None
        return await asyncio.to_thread(_scan, entry.output_dir, since)


__all__ = [
    "CANCEL_GRACE_SEC", "ExecutionTracker", "RuntimeArtifact", "RuntimeTaskStatus",
    "spawn_process", "terminate_process",
]
