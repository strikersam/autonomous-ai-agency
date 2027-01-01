"""packages/scheduler/sync.py — keep one process's schedules equal to the stored ones.

The web process and the worker each hold the schedules in memory. Without this a schedule
made, paused or deleted in the dashboard would reach the worker only at its next restart,
and the dashboard would go on showing the one-time jobs the worker has long finished.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from packages.scheduler.scheduler import AgentScheduler, _store_call

log = logging.getLogger("qwen-proxy")

SYNC_EVERY_S = 15.0
_EDITABLE = ("name", "description", "instruction", "agent_id", "runtime_id", "model",
             "task_type", "requires_approval", "tags")


class ScheduleSync:
    """One direction only: stored schedules win over the ones in memory."""

    def __init__(self, scheduler: AgentScheduler) -> None:
        self._scheduler = scheduler
        self._stored: set[str] = set()  # seen in the store before, so a missing row was deleted

    async def once(self) -> None:
        """Take over what changed in the store since the last call."""
        scheduler = self._scheduler
        if scheduler._store is None:
            return
        before, unsaved = set(scheduler._jobs), set(scheduler._unsaved)
        rows = await _store_call(getattr(scheduler._store, "read_all", scheduler._store.load_all))
        if rows is None:
            return  # the database cannot be reached; that deletes nothing
        unsaved |= scheduler._unsaved
        docs = {str(d["job_id"]): d for d in rows if d.get("job_id")}
        for job_id in self._stored - set(docs):
            scheduler._deregister_and_forget(job_id)
        for job_id, doc in docs.items():
            if job_id in unsaved:
                continue
            if job_id in scheduler._jobs:
                self._take_over(job_id, doc)
            elif job_id not in before | scheduler._deleted and not _finished(doc):
                scheduler.adopt(doc)
        self._stored = set(docs)

    def _take_over(self, job_id: str, doc: dict[str, Any]) -> None:
        scheduler = self._scheduler
        job = scheduler._jobs[job_id]
        if job_id in scheduler._removing:
            return
        for field in _EDITABLE:
            if field in doc:
                setattr(job, field, doc[field])
        if (doc.get("run_count") or 0) > job.run_count:
            job.run_count, job.last_run = doc["run_count"], doc.get("last_run")
        if not scheduler.fires_on_cron:
            job.fail_count = int(doc.get("fail_count") or 0)
        cron, enabled = doc.get("cron") or job.cron, bool(doc.get("enabled", True))
        if (cron, enabled) != (job.cron, job.enabled):
            job.cron, job.enabled = cron, enabled
            scheduler.reregister(job)  # also ends a pause set in this process

    async def run_forever(self, every_s: float = SYNC_EVERY_S) -> None:
        """Call :meth:`once` again and again. Ends only when cancelled."""
        while True:
            try:
                await self.once()
            except Exception as exc:  # noqa: BLE001 - the next round tries again
                log.warning("Schedules not read from the database: %s", exc)
            await asyncio.sleep(every_s)


def _finished(doc: dict[str, Any]) -> bool:
    return "run-once" in (doc.get("tags") or []) and (doc.get("run_count") or 0) > 0
