"""packages/runs/fleet.py — worker presence and operator control for composition workers.

Worker processes do not share memory, so pause, resume and drain live in the run
store's ``run_workers`` collection, which every worker reads at the start of a tick:

* one document per worker (``_id`` = worker id): host, pid, start time, last seen,
  the run it is working on, its state, and an optional per worker ``command``;
* one fleet document (``_id`` = ``"_fleet"``): ``paused`` and ``draining`` for all.

``pause`` stops a worker from claiming new runs (a run it is in finishes its pass);
``drain`` does the same and then ends the worker's ``run_forever`` loop; ``resume``
clears both. Nothing here runs commands: a command is one of three fixed words.

Platform controls (the kill switch, ``PROVIDER_PRIVACY_MODE``, limits) are saved in
the main store and applied to one process's environment. ``sync_platform_controls``
re-applies them in a worker process every ``SYNC_EVERY_S`` seconds, so a kill switch
flipped in the dashboard reaches every worker within that interval.
"""
from __future__ import annotations

import logging
import os
import socket
import time
from typing import Any, Literal

from pydantic import BaseModel

from packages.runs.store import RunStore

log = logging.getLogger("qwen-proxy")

RUN_WORKERS = "run_workers"
FLEET_ID = "_fleet"
SYNC_EVERY_S = 15.0
COMMANDS = ("pause", "resume", "drain")
Command = Literal["pause", "resume", "drain"]


class WorkerView(BaseModel):
    """One worker as the dashboard shows it."""

    worker_id: str
    host: str = ""
    pid: int | None = None
    started_at: float | None = None
    last_seen: float | None = None
    state: str = "active"
    command: str | None = None
    current_run: str | None = None
    alive: bool = False


class FleetView(BaseModel):
    """The fleet switch and every worker seen in the last day."""

    paused: bool = False
    draining: bool = False
    updated_by: str | None = None
    updated_at: float | None = None
    workers: list[WorkerView]


class WorkerFleet:
    """Reads and writes the ``run_workers`` collection."""

    def __init__(self, store: RunStore) -> None:
        self._table = store.table(RUN_WORKERS)

    async def beat(self, worker_id: str, state: str, current_run: str | None,
                   started_at: float, now: float | None = None) -> None:
        """Record that *worker_id* is alive (an upsert; never raises)."""
        doc = {"worker_id": worker_id, "host": socket.gethostname(), "pid": os.getpid(),
               "started_at": started_at, "last_seen": now or time.time(), "state": state,
               "current_run": current_run}
        try:
            if not await self._table.insert_if_absent(worker_id, doc):
                await self._table.compare_and_set(worker_id, {}, doc)
        except Exception:
            log.warning("worker fleet: heartbeat of %s failed", worker_id, exc_info=True)

    async def directive(self, worker_id: str) -> str | None:
        """``"drain"``, ``"pause"`` or ``None`` for *worker_id* (fleet switch first)."""
        try:
            fleet = await self._table.get(FLEET_ID) or {}
            own = await self._table.get(worker_id) or {}
        except Exception:
            log.warning("worker fleet: control read failed; pausing to be safe", exc_info=True)
            return "pause"  # fail closed: an unreadable switch never lets work start
        if fleet.get("draining") or own.get("command") == "drain":
            return "drain"
        if fleet.get("paused") or own.get("command") == "pause":
            return "pause"
        return None

    async def command(self, command: Command, actor: str, worker_id: str | None = None) -> None:
        """Apply *command* to one worker, or to the whole fleet when *worker_id* is None."""
        if command not in COMMANDS:
            raise ValueError(f"unknown command {command!r}")
        now = time.time()
        if worker_id is None:
            doc = {"paused": command == "pause", "draining": command == "drain",
                   "updated_by": actor, "updated_at": now}
            if not await self._table.insert_if_absent(FLEET_ID, doc):
                await self._table.compare_and_set(FLEET_ID, {}, doc)
            return
        if await self._table.get(worker_id) is None:
            raise KeyError(worker_id)
        await self._table.compare_and_set(worker_id, {}, {
            "command": None if command == "resume" else command,
            "command_by": actor, "command_at": now})

    async def view(self, now: float | None = None, alive_s: float = 60.0) -> FleetView:
        """The fleet switch and the workers seen in the last day, newest first."""
        now = now or time.time()
        docs = await self._table.find({})
        fleet = next((d for d in docs if d.get("_id") == FLEET_ID), {})
        workers = [WorkerView(**{k: v for k, v in d.items() if k in WorkerView.model_fields},
                              alive=now - float(d.get("last_seen") or 0) < alive_s)
                   for d in docs if d.get("_id") != FLEET_ID
                   and now - float(d.get("last_seen") or 0) < 86_400]
        workers.sort(key=lambda w: w.last_seen or 0, reverse=True)
        return FleetView(paused=bool(fleet.get("paused")), draining=bool(fleet.get("draining")),
                         updated_by=fleet.get("updated_by"), updated_at=fleet.get("updated_at"),
                         workers=workers)


_last_sync = {"at": 0.0}


async def sync_platform_controls(now: float | None = None) -> None:
    """Re-apply dashboard overrides in this process at most every ``SYNC_EVERY_S``. Never raises."""
    now = now or time.time()
    if now - _last_sync["at"] < SYNC_EVERY_S:
        return
    _last_sync["at"] = now
    try:
        from packages.config.control_overrides import apply_from_db

        await apply_from_db()
    except Exception:
        log.warning("worker fleet: could not re-apply platform controls", exc_info=True)
