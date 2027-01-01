"""services/web_companion.py — what the web process still does when a worker runs the tasks.

Its schedules follow the stored ones and are fired by the worker only. Alerts are collected
in the web process, so turning them into fix tasks stays here; the worker then runs those.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

log = logging.getLogger("qwen-proxy")

ALERTS_EVERY_S = 300.0


async def start(scheduler: Any, task_store: Any) -> list[asyncio.Task]:
    """Leave the work to the worker and return the loops to cancel at shutdown."""
    from packages.scheduler.sync import ScheduleSync
    from services.background import _hydrate_scheduler_bounded
    from services.process_role import leave_work_to_worker
    from tasks.automation import TaskAutomationService

    leave_work_to_worker(True)
    scheduler.fires_on_cron = False
    # "Run now" in the dashboard makes a queued task, as the worker's scheduler does.
    scheduler.set_on_fire(TaskAutomationService(store=task_store).handle_scheduled_job)
    scheduler.attach_main_loop(asyncio.get_running_loop())
    await _hydrate_scheduler_bounded(scheduler)  # never raises
    return [asyncio.create_task(ScheduleSync(scheduler).run_forever()),
            asyncio.create_task(_alerts_loop())]


def stop(scheduler: Any) -> None:
    """Undo :func:`start`, so a later start in this process begins clean."""
    from services.process_role import leave_work_to_worker

    leave_work_to_worker(False)
    scheduler.fires_on_cron = True


async def _alerts_loop() -> None:
    """Queue fix tasks for open alerts, as the dispatcher does when it runs here."""
    from packages.config import settings
    from packages.config.autonomy_limits import kill_switch_engaged

    while True:
        await asyncio.sleep(ALERTS_EVERY_S)
        if kill_switch_engaged() or not settings.is_agency_auto_triage_enabled:
            continue
        try:
            from agent.sam_actions import fix_alerts

            await fix_alerts("system:ceo")
        except Exception as exc:  # noqa: BLE001 - the next round tries again
            log.warning("Open alerts not turned into tasks: %s", type(exc).__name__)
