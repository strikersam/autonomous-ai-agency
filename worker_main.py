"""worker_main.py — always-on background worker entrypoint.

Runs the RuntimeManager, TaskDispatcher, CEO Agency loop, and SCHEDULER
**without** the FastAPI HTTP server.  Deploy as a separate Render worker
service (``type: worker``) so task execution and the CEO loop continue 24×7
even when the web process is sleeping due to inactivity on the free tier.

Usage::

    python worker_main.py

Environment
-----------
STORAGE_BACKEND    "sqlite" or "mongodb" (default: mongodb)
MONGO_URL          MongoDB connection string (required if STORAGE_BACKEND=mongodb)
RUN_BACKGROUND_IN_WEB
                   Set to "false" on the web service once this worker is
                   deployed, so background work is not double-processed.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from pathlib import Path
from typing import Any

# Ensure the repo root is on sys.path so all internal imports resolve.
ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from dotenv import load_dotenv

load_dotenv()

# Count outbound bytes per destination before any MongoDB client exists (Render bills
# outbound bandwidth; packages/telemetry/egress_meter.py).
from packages.telemetry.egress_meter import start_unless_testing as _start_egress_meter  # noqa: E402

_start_egress_meter()

# `defaults` belongs to Formatter, not basicConfig: passing it to basicConfig raised
# ValueError at import, so this worker could never start.
_log_handler = logging.StreamHandler()
_log_handler.setFormatter(logging.Formatter(
    "%(asctime)s [%(levelname)s] %(worker)s %(message)s",
    defaults={"worker": "[worker]"},
))
logging.basicConfig(level=logging.INFO, handlers=[_log_handler])
log = logging.getLogger("worker")


def _connect() -> tuple[Any, Any]:
    """The scheduler and the task store, both on the shared database.

    Taken from ``backend.server``: the agents' code imports it anyway, and a late import
    would put a second, unconnected scheduler in place of the worker's. Its web app is not
    started here.
    """
    from backend import server
    from tasks.store import get_task_store

    server._wire_feature_stores()
    return server.SCHEDULER, get_task_store()


def _stop_on_signal() -> asyncio.Event:
    """Set on SIGTERM / SIGINT, also while the worker still starts."""
    stop_event = asyncio.Event()

    def _handle_signal() -> None:
        log.info("Shutdown signal received — finishing running tasks, then stopping …")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _handle_signal)
    return stop_event


async def _main() -> None:
    """Bootstrap services and run until SIGTERM / SIGINT."""
    stop_event = _stop_on_signal()
    try:
        # Before any task or background service asks for a temporary folder.
        from runtimes.adapters.workspace_baseline import use_roomy_temp_dir

        use_roomy_temp_dir(ROOT_DIR)
    except Exception as exc:  # noqa: BLE001 - the worker can still run in the usual folder
        log.warning("Temporary folder not checked (non-fatal): %s", exc)

    from services.background import start_background_services

    scheduler, task_store = _connect()

    log.info("Worker starting — STORAGE_BACKEND=%s", os.environ.get("STORAGE_BACKEND", "mongodb"))

    # Durable run indexes (non-fatal). The web lifespan's ensure_bootstrap lives
    # in backend/server.py and seeds web-only data, so the worker only needs
    # the run store's indexes; the old `from db import ensure_bootstrap` never
    # resolved and always fell into the warning branch.
    try:
        from packages.runs.store import get_run_store

        await asyncio.wait_for(get_run_store().ensure_indexes(), timeout=10)
        log.info("Run store indexes ensured")
    except Exception as exc:  # noqa: BLE001
        log.warning("Run store indexes deferred: %s — continuing", exc)

    # Dashboard-set platform controls, applied before the loops read them.
    # This worker runs the same background services as the web process, so a
    # control chosen in the dashboard has to reach both — otherwise turning the
    # CEO loop off in the UI would stop it on the web service while the worker
    # kept running it. Best-effort, and ordered before start_background_services
    # for the same reason as in the web lifespan. Bounded with the same 5s
    # timeout too: an unreachable settings store must not hold worker startup
    # open indefinitely.
    try:
        from packages.config.control_overrides import apply_from_db

        applied = await asyncio.wait_for(apply_from_db(), timeout=5)
        if applied:
            log.info("Platform controls applied from dashboard: %s", sorted(applied))
    except Exception as exc:  # noqa: BLE001
        log.warning("Platform control overrides not applied: %s", exc)

    # Before the services start, so a stall during their startup is named too.
    try:
        from services.loop_watchdog import start_loop_watchdog
        start_loop_watchdog()
    except Exception as exc:  # noqa: BLE001 - diagnostics must never block the worker
        log.warning("Loop stall watchdog not started (non-fatal): %s", exc)
    bg = await start_background_services(
        workspace_root=ROOT_DIR,
        task_store=task_store,
        scheduler=scheduler,
    )
    # The worker makes model calls of its own, so it must act on the retirements
    # it sees; the web process only learns from its own calls.
    from packages.ai.model_retirement import auto_heal_loop, env_probes_async
    heal_task = asyncio.create_task(auto_heal_loop(env_probes_async))
    heal_task.add_done_callback(lambda t: t.cancelled() or t.exception())
    from packages.config.deploy_settings import worker_finish_minutes
    from services import worker_duties

    duties = worker_duties.start(scheduler)
    log.info("All background services started — worker is running")

    await stop_event.wait()

    await worker_duties.finish_running_tasks(worker_finish_minutes() * 60)
    for duty in duties:
        duty.cancel()
    await bg.stop()
    log.info("Worker shut down cleanly")


if __name__ == "__main__":
    asyncio.run(_main())
