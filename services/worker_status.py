"""services/worker_status.py — the worker's sign of life, for the web process to show.

The worker has no web address of its own. It writes one small note to the shared settings
store every half minute, and the web process reads it: without that, tasks would stop
without a visible reason when the worker's server is down.
"""
from __future__ import annotations

import logging
import time
from typing import Any

log = logging.getLogger("qwen-proxy")

STATE_KEY = "worker_status"
WRITE_EVERY_S = 30.0
SILENT_AFTER_S = 180.0


async def report(*, finishing: bool = False) -> None:
    """Write that this worker is alive, its version and how many tasks it runs."""
    from db import get_store
    from tasks import deploy_hold
    from version import deployed_commit

    note = {"at": time.time(), "commit": deployed_commit(), "running": len(deploy_hold.running()),
            "finishing": finishing, "agents": _agents_available()}
    await get_store().app_settings.update_one(
        {"key": STATE_KEY}, {"$set": {"key": STATE_KEY, "value": note}}, upsert=True)


def _agents_available() -> int:
    from runtimes.manager import get_runtime_manager

    return sum(1 for rt in get_runtime_manager().list_runtimes() if rt.get("available"))


async def read() -> dict[str, Any] | None:
    """The last note, or ``None`` when no worker has ever written one."""
    from db import get_store

    doc = await get_store().app_settings.find_one({"key": STATE_KEY})
    note = doc.get("value") if isinstance(doc, dict) else None
    return note if isinstance(note, dict) and note.get("at") else None


async def health() -> tuple[str, str]:
    """Doctor status and detail. Names no server, address or task."""
    note = await read()
    if note is None:
        return "fail", "No task worker has reported yet, so no task runs"
    silent = time.time() - float(note["at"])
    if silent > SILENT_AFTER_S:
        return "fail", f"The task worker has been silent for {int(silent // 60)} min, so no task runs"
    if note.get("finishing"):
        return "pass", "The task worker finishes its tasks before an update"
    if not note.get("agents"):
        return "warn", "The task worker runs, but none of its agents is available"
    return "pass", f"The task worker is running {int(note.get('running') or 0)} task(s)"
