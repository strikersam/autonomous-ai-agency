"""services/worker_duties.py — what only the separate worker process does (``worker_main.py``).

It follows schedule changes made in the dashboard, tells the web process that it is alive,
frees the model providers when all of them are blocked, removes old task folders, and finishes its tasks before it
stops, so an update of the worker cuts off nothing either.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from tasks import deploy_hold

log = logging.getLogger("qwen-proxy")

_BRAIN_EVERY_S = 300.0
_LOOK_EVERY_S = 2.0


def start(scheduler: Any) -> list[asyncio.Task]:
    """Start the worker's own loops; the caller cancels them at shutdown."""
    from packages.scheduler.sync import ScheduleSync
    from services.disk_guard import disk_guard_loop

    return [asyncio.create_task(ScheduleSync(scheduler).run_forever()),
            asyncio.create_task(_report_loop()),
            asyncio.create_task(_brain_loop()),
            asyncio.create_task(disk_guard_loop())]  # the tasks' folders are on this disk


async def finish_running_tasks(limit_s: float) -> bool:
    """Start no new task and wait for the running ones; True when none is left.

    A task that runs longer than *limit_s* is stopped and goes on later from its last
    finished step, as after any restart.
    """
    if limit_s <= 0:
        return not deploy_hold.running()
    ends = time.monotonic() + limit_s
    deploy_hold.hold(limit_s + 60)
    await _report(finishing=True)
    while (left := deploy_hold.running()) and time.monotonic() < ends:
        await asyncio.sleep(_LOOK_EVERY_S)
    if left:
        log.warning("Worker stops although %d task(s) still run; they go on later", len(left))
    return not left


async def _report(*, finishing: bool = False) -> None:
    from services import worker_status

    try:
        await worker_status.report(finishing=finishing)
    except Exception as exc:  # noqa: BLE001 - the next report tries again
        log.warning("Worker status not written: %s", type(exc).__name__)


async def _report_loop() -> None:
    from services.worker_status import WRITE_EVERY_S

    while True:
        await _report(finishing=deploy_hold.active())
        await asyncio.sleep(WRITE_EVERY_S)


async def _brain_loop() -> None:
    """The web process's self-heal only reaches its own list of blocked providers."""
    from services.self_heal import _heal_brain_failover

    while True:
        await asyncio.sleep(_BRAIN_EVERY_S)
        try:
            await _heal_brain_failover()
        except Exception as exc:  # noqa: BLE001
            log.warning("Blocked model providers not checked: %s", type(exc).__name__)
