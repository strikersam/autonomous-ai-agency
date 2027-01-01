"""services/specialist_activity.py — when a company specialist really worked, and on what.

The specialist records carry ``last_activity`` and ``success_count`` that nothing ever wrote, so
the company page showed no time at all. The facts are in the agent and task stores, where each
specialist is the agent ``specialist:<id>``.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger("qwen-proxy")


async def with_activity(specialists: list[Any]) -> list[Any]:
    """Copies of *specialists* with their real last activity, finished tasks and status."""
    from agents.store import get_agent_store
    from tasks.models import TaskStatus
    from tasks.store import get_task_store

    if not specialists:
        return []
    try:
        agents = {a.agent_id: a for a in await get_agent_store().list_all()}
        done = await get_task_store().count_by_agent(statuses={TaskStatus.DONE})
        running = await get_task_store().count_by_agent(statuses={TaskStatus.IN_PROGRESS})
    except Exception as exc:  # noqa: BLE001 - the page still lists the specialists
        log.warning("Specialist activity unavailable: %s", exc)
        return specialists
    shown = []
    for spec in specialists:
        agent_id = f"specialist:{spec.id}"
        used = getattr(agents.get(agent_id), "last_used_at", None)
        update: dict[str, Any] = {"success_count": done.get(agent_id, 0)}
        if used:
            update["last_activity"] = datetime.fromtimestamp(float(used), tz=timezone.utc)
        if spec.status in ("available", "busy"):
            update["status"] = "busy" if running.get(agent_id) else "available"
        shown.append(spec.model_copy(update=update))
    return shown
