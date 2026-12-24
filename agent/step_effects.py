"""What a step's commands did to the project's files besides what the step reported.

An agent that runs ``mv a.py lib/a.py`` or ``rm b.py`` in its sandbox reports no changed file.
Committing only the reported ones lost the move, and committing only the deletion lost the file.
So after each step the sandbox as a whole is compared with what the steps so far delivered: a copy
in one step whose original goes in another, or a look that failed, is caught by the next one.
"""
from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("qwen-proxy")

# What test runs leave behind in a project that does not ignore it: never part of a move.
CACHES = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules",
                    ".coverage", ".hypothesis", ".tox", ".nyc_output", ".eslintcache", ".DS_Store"})


def side_files(result: dict[str, Any]) -> list[str]:
    """What commands deleted, moved or put back in this step."""
    return [*(result.get("deleted_files") or []), *(result.get("moved_files") or [])]


def all_files(result: dict[str, Any]) -> list[str]:
    """Everything this step changed: what it reported and what its commands moved or deleted."""
    return list(dict.fromkeys([*(result.get("changed_files") or []), *side_files(result)]))


def _delivered(steps: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    """The files the applied *steps* put into the change, and those they took out of the project."""
    from services.sandbox_extract import project_name

    there: set[str] = set()
    gone: set[str] = set()
    for step in steps:
        if step.get("status") != "applied":
            continue
        deleted = set(step.get("deleted_files") or [])
        kept = {project_name(f) for f in all_files(step)} - deleted
        there, gone = (there | kept) - deleted, (gone | deleted) - kept
    return there, gone


async def note(session: Any, earlier: list[dict[str, Any]], result: dict[str, Any]) -> None:
    """Add to *result* the files that vanished since the *earlier* steps, and those that arrived.

    While nothing of the project is gone, a new file nobody reported is likely a by-product and
    stays unmentioned, as before. Once something is, it may be where that went.
    """
    if getattr(session, "extract_changes_to_worktree", None) is None:
        return
    from services.sandbox_extract import absent, created, deleted, project_name

    try:
        there, gone = _delivered(earlier)
        reported = {project_name(f) for f in result.get("changed_files") or []}
        missing = await absent(session, sorted(there | gone | reported))
        gone_now = await deleted(session)
        vanished = (gone_now - gone) | (missing & (there | reported))
        arrived = gone - missing - gone_now - reported
        if gone or vanished:
            new = {f for f in await created(session) if not CACHES & set(f.split("/"))}
            arrived |= new - there - reported
    except Exception:
        log.warning("Could not list what the step's commands did to the files", exc_info=True)
        result["files_unknown"] = True
        return
    if vanished:
        result["deleted_files"] = sorted(vanished)
    if arrived:
        result["moved_files"] = sorted(arrived)


def blockers(steps: list[dict[str, Any]]) -> list[str]:
    """Why no pull request may open: nobody could tell what the last step did to the files."""
    applied = [step for step in steps if step.get("status") == "applied"]
    if applied and applied[-1].get("files_unknown"):
        return ["Could not list which files the commands moved or deleted, so the change may be incomplete."]
    return []
