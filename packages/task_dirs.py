"""Temporary folders of one run, marked as in use for as long as their process lives.

A killed process cannot clean up after itself. Age alone is a poor sign of a leftover:
a task may run for 24 hours, so a crash loop could fill the disk long before a folder
counted as old. The mark is a lock on the folder, which the kernel drops when the
process ends, so a leftover can be told from a running task within minutes.
"""
from __future__ import annotations

import os
import tempfile
import threading
import weakref

try:
    import fcntl
except ImportError:  # Windows: only the age of a folder counts there
    fcntl = None  # type: ignore[assignment]

_claims: dict[str, int] = {}
_claims_lock = threading.Lock()


def _lock(path: str) -> int | None:
    """Lock the folder *path*; ``None`` when another holder has it or locks do not work here."""
    if fcntl is None:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def claim(path: str) -> None:
    """Mark the folder *path* as in use by this process until :func:`release`."""
    fd = _lock(path)
    if fd is None:
        return
    with _claims_lock:
        old = _claims.pop(path, None)
        _claims[path] = fd
    if old is not None:
        os.close(old)


def release(path: str) -> None:
    """Drop the mark; if the folder could not be deleted, the next cleanup may take it."""
    with _claims_lock:
        fd = _claims.pop(path, None)
    if fd is not None:
        os.close(fd)


def is_abandoned(path: str) -> bool:
    """True when no live process holds *path*; False when that cannot be told."""
    fd = _lock(path)
    if fd is None:
        return False
    os.close(fd)
    return True


class TaskDir(tempfile.TemporaryDirectory):
    """A temporary folder the cleanup leaves alone while this process uses it.

    *prefix* must start with one of ``workspace_baseline.TASK_DIRS``.
    """

    def __init__(self, prefix: str, *, ignore_cleanup_errors: bool = False) -> None:
        super().__init__(prefix=prefix, ignore_cleanup_errors=ignore_cleanup_errors)
        claim(self.name)
        self._release = weakref.finalize(self, release, self.name)

    def cleanup(self) -> None:
        """Delete the folder and drop the mark, also when deleting fails."""
        try:
            super().cleanup()
        finally:
            self._release()
