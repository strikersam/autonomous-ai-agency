"""Remove the private task copies a killed process left behind.

Production 2026-12-23: on Altare the temp folder is the app folder, a deploy kills
running tasks, and each new copy took in the older ones. The total tripled per
interrupted task until the disk was over its limit and the host stopped the app.
"""
from __future__ import annotations

import logging
import os
import shutil
import tempfile
import time

log = logging.getLogger("qwen-proxy")

# Folders only this app makes: ``InternalAgentAdapter``, ``clone_repo_workspace``, ``RunResume``.
SCRATCH_PREFIXES = ("llm-task-wt-", "llm-task-copy-", "llm-task-clone-", "task-resume-")
MIN_AGE_S = 2 * 3600.0


def _is_leftover(entry: os.DirEntry[str], cutoff: float) -> bool:
    """True for a task folder untouched since *cutoff*; a link is never followed.

    ``st_ctime``, because ``copytree`` gives a new copy the old mtime of its source.
    """
    if not entry.name.startswith(SCRATCH_PREFIXES) or not entry.is_dir(follow_symlinks=False):
        return False
    return entry.stat(follow_symlinks=False).st_ctime < cutoff


def sweep_leftover_copies(run_limit_s: float = 0.0) -> list[str]:
    """Delete task folders older than any run can last; return the names removed.

    *run_limit_s* is the longest a task may run: a folder is kept for twice that,
    and never less than two hours, so a running task's copy is not touched.
    """
    root = tempfile.gettempdir()
    cutoff = time.time() - max(MIN_AGE_S, 2 * run_limit_s)
    removed: list[str] = []
    try:
        with os.scandir(root) as entries:
            found = list(entries)
    except OSError as exc:
        log.warning("Leftover task copies: cannot list the temp folder: %s", exc)
        return removed
    for entry in found:
        try:
            if not _is_leftover(entry, cutoff):
                continue
            shutil.rmtree(entry.path)
            removed.append(entry.name)
        except OSError as exc:
            log.warning("Leftover task copy %s could not be removed: %s", entry.name, exc)
    if removed:
        log.info("Removed %d leftover task copies", len(removed))
    return removed
