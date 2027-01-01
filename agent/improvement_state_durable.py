"""agent/improvement_state_durable.py — the improvement loop's memory, across restarts.

``ImprovementLoop`` keeps its known issues in ``.claude/state/improvement-state.json``.
That file is gitignored and the container's disk is wiped on every Render deploy,
so each boot forgot every issue it had already filed and scheduled the same
``fix:`` jobs again (about six per deploy, 2026-11). This module mirrors the
state into the shared database through ``packages.storage.state_persistence``
(gated by the live ``AGENCY_STATE_PERSISTENCE_ENABLED`` control) and reads it
back once when the loop starts.

The Motor collection is bound to the server's event loop, while the loop scans
on its own thread. So writes are handed to the server loop without waiting, and
the one read runs on the scan thread, blocking that thread and never the loop.
Nothing here raises: a database that is off or unreachable leaves the local file
as the only copy, exactly as before.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

log = logging.getLogger("qwen-proxy")

COLLECTION = "improvement_loop_state"
DOC_KEY = "state"
_MAX_RESOLVED = 200  # resolved history kept in the durable copy (bounded document)
_LOAD_TIMEOUT_S = 10.0
_COUNTERS = ("scan_count", "issues_detected", "issues_resolved")


def current_loop() -> asyncio.AbstractEventLoop | None:
    """The running loop when called from server startup, else ``None``."""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _usable(loop: asyncio.AbstractEventLoop | None) -> bool:
    return loop is not None and not loop.is_closed() and loop.is_running()


def _collection() -> Any | None:
    try:
        from packages.storage.state_persistence import collection

        return collection(COLLECTION)
    except Exception:  # noqa: BLE001 - no persistence layer means file only
        return None


async def _find() -> dict | None:
    col = _collection()
    if col is None:
        return None
    doc = await col.find_one({"key": DOC_KEY})
    state = (doc or {}).get("state")
    return state if isinstance(state, dict) else None


async def _write(state: dict) -> None:
    col = _collection()
    if col is None:
        return
    await col.update_one({"key": DOC_KEY}, {"$set": {"key": DOC_KEY, "state": state}}, upsert=True)


def load(loop: asyncio.AbstractEventLoop | None) -> dict | None:
    """The durable state, or ``None``. Call from a worker thread, never on *loop*."""
    if not _usable(loop) or current_loop() is loop:
        return None
    try:
        return asyncio.run_coroutine_threadsafe(_find(), loop).result(timeout=_LOAD_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - unreadable means "nothing durable yet"
        log.warning("ImprovementLoop: durable state unreadable, using the local file: %s", exc)
        return None


def _snapshot(state: dict) -> dict:
    out = dict(state)
    out["resolved_issues"] = list(state.get("resolved_issues") or [])[-_MAX_RESOLVED:]
    return out


def save(loop: asyncio.AbstractEventLoop | None, state: dict) -> bool:
    """Mirror *state* to the database without waiting. Returns whether it was queued."""
    if not _usable(loop):
        return False
    try:
        future = asyncio.run_coroutine_threadsafe(_write(_snapshot(state)), loop)
    except Exception as exc:  # noqa: BLE001 - the local file still holds the state
        log.debug("ImprovementLoop: durable save not queued: %s", exc)
        return False

    def _done(f: Any) -> None:
        if not f.cancelled() and f.exception() is not None:
            log.warning("ImprovementLoop: durable save failed: %s", f.exception())

    future.add_done_callback(_done)
    return True


def merge(local: dict, durable: dict) -> dict:
    """Union of two states: every known issue survives, counters never go back."""
    out = dict(local)
    active = list(local.get("active_issues") or [])
    titles = {i.get("title") for i in active}
    resolved_at: dict[Any, str] = {}  # issue id → when the occurrence that was resolved began
    for issue in list(local.get("resolved_issues") or []) + list(durable.get("resolved_issues") or []):
        key = issue.get("issue_id")
        if key:
            resolved_at[key] = max(resolved_at.get(key, ""), str(issue.get("detected_at") or ""))
    for issue in durable.get("active_issues") or []:
        if issue.get("title") not in titles:
            active.append(issue)
            titles.add(issue.get("title"))
    # An issue resolved in either copy is not active any more, unless it came back later.
    out["active_issues"] = [i for i in active if i.get("issue_id") not in resolved_at
                            or str(i.get("detected_at") or "") > resolved_at[i.get("issue_id")]]
    seen: set = set()
    resolved: list[dict] = []
    for issue in list(durable.get("resolved_issues") or []) + list(local.get("resolved_issues") or []):
        key = issue.get("issue_id")
        if key in seen:
            continue
        seen.add(key)
        resolved.append(issue)
    out["resolved_issues"] = resolved
    for name in _COUNTERS:
        out[name] = max(int(local.get(name) or 0), int(durable.get(name) or 0))
    for name in ("last_scan", "last_test_run", "last_test_result", "failing_tests"):
        if not out.get(name) and durable.get(name):
            out[name] = durable[name]
    return out
