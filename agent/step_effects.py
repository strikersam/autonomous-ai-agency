"""What a step's commands did to the project's files besides what the step reported.

An agent that runs ``mv a.py lib/a.py`` or ``rm b.py`` in its sandbox reports no changed file.
Committing only the reported ones lost the move, and committing only the deletion lost the file.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("qwen-proxy")

# What test runs leave behind in a project that does not ignore it: never part of a move.
CACHES = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules",
                    ".coverage", ".hypothesis", ".tox", ".nyc_output", ".eslintcache", ".DS_Store"})


@dataclass(frozen=True)
class Files:
    """The project's files in the sandbox that are not as the run found them."""

    new: frozenset[str] = frozenset()
    gone: frozenset[str] = frozenset()


async def look(session: Any) -> Files | None:
    """The new and missing files now; ``None`` without a sandbox, or when it cannot be told."""
    if getattr(session, "extract_changes_to_worktree", None) is None:
        return None
    from services.sandbox_extract import created, deleted

    try:
        new = {f for f in await created(session) if not CACHES & set(f.split("/"))}
        return Files(frozenset(new), await deleted(session))
    except Exception:
        log.warning("Could not list what the step's commands did to the files", exc_info=True)
        return None


async def note(session: Any, before: Files | None, result: dict[str, Any]) -> None:
    """Add to *result* the files that vanished in this step, and those that took their place.

    Without a file that vanished, a new one is likely a by-product and stays unmentioned, as before.
    """
    after = await look(session) if before is not None else None
    if before is None or after is None:
        return
    vanished = (after.gone - before.gone) | (before.new - after.new)
    back = before.gone - after.gone
    if vanished:
        result["deleted_files"] = sorted(vanished)
    if arrived := back | ((after.new - before.new) if vanished else frozenset()):
        result["moved_files"] = sorted(arrived)


def side_files(result: dict[str, Any]) -> list[str]:
    """What commands deleted, moved or put back in this step."""
    return [*(result.get("deleted_files") or []), *(result.get("moved_files") or [])]


def all_files(result: dict[str, Any]) -> list[str]:
    """Everything this step changed: what it reported and what its commands moved or deleted."""
    return list(dict.fromkeys([*(result.get("changed_files") or []), *side_files(result)]))
