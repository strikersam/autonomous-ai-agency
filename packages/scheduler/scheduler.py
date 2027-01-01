"""agent/scheduler.py — Scheduled Agent Jobs

Cron-based job scheduler.  Each job holds an agent instruction that is
dispatched (via the *on_fire* callback) when its cron schedule fires.
External webhooks can also fire jobs immediately via :meth:`trigger`.

Requires ``apscheduler`` (installed as a dependency).  When apscheduler is
not available the scheduler still works — jobs are registered and can be
triggered manually; the background cron execution is simply disabled.
"""
from __future__ import annotations

import logging
import secrets
import time
import asyncio
import inspect
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

# The loop registry defines tens of schedules. Hundreds means something is
# creating them without bound, and the operator needs to hear about it.
_BACKLOG_ALERT_THRESHOLD = 200

# A run-once job on an every-minute cron ("* * * * *") gets a fresh fire
# opportunity every 60s by construction. If it hasn't fired within this
# window, it provably never will — APScheduler doesn't retroactively fire a
# past-due cron match, so there is no future minute where this row's luck
# changes. This is NOT a heuristic the way the 7-day SCHEDULE_RUN_ONCE_TTL_DAYS
# fallback below is: it is a mathematical fact about the "* * * * *" pattern.
# Deliberately does not generalize to other cron patterns (e.g. the
# improvement loop's daily "0 9 * * *" low-priority fix jobs legitimately
# wait up to ~24h for their one scheduled window — collapsing this to a
# blanket short TTL would delete those before they ever get to fire).
#
# 2026-08-03: the 7-day fallback proved far too slow to contain a live crash
# loop — every-minute agency-directive jobs (see agent/agency.py
# _dispatch_directive, always cron="* * * * *") regrew the backlog from a
# fresh purge to 1137 rows (1075 of them agency-prefixed) within ~5.5 hours,
# re-triggering the same OOM (status 137) restart cycle the 7-day rule was
# supposed to prevent. This adds a second, much tighter net for exactly the
# pattern that's actually compounding, without touching the general case.
_EVERY_MINUTE_ORPHAN_AGE_SEC = 600  # 10 minutes — ~10x the trigger's own interval


def _run_once_max_age_sec() -> float:
    """The one retention policy for unfired one-shots, read from its owner.

    ``packages/scheduler/cleanup.py`` already defines this window and honours
    SCHEDULE_RUN_ONCE_TTL_DAYS. Re-declaring it here would give the per-tick
    sweep and the boot sweep two different opinions about when a schedule is
    dead — so borrow it rather than restate it. Imported lazily because
    cleanup.py imports from this module.
    """
    try:
        from packages.scheduler.cleanup import _SCHEDULE_RUN_ONCE_TTL_DAYS
        return _SCHEDULE_RUN_ONCE_TTL_DAYS * 24 * 3600
    except Exception:  # pragma: no cover - defensive
        return 7 * 24 * 3600

log = logging.getLogger("qwen-scheduler")


# One worker: store calls from coroutines keep their submission order, as they did
# when they ran inline on the loop. With a wider pool an upsert and the remove that
# follows it could swap, and the deleted job would reappear on the next hydrate.
_STORE_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sched-store")


async def _store_call(fn: Callable[..., Any], *args: Any) -> Any:
    """Call a persistence method without blocking the event loop.

    Async stores are awaited. A synchronous store (the pymongo ``ScheduleStore``)
    runs in a worker thread: ``load_all`` over a few hundred rows took 3-6 s on
    Render and the watchdog named it as the loop blocker, failing health checks.
    """
    if inspect.iscoroutinefunction(fn):
        return await fn(*args)
    result = await asyncio.get_running_loop().run_in_executor(_STORE_POOL, fn, *args)
    return (await result) if inspect.isawaitable(result) else result

try:
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger

    _HAS_APSCHEDULER = True
except ImportError:  # pragma: no cover
    _HAS_APSCHEDULER = False


@dataclass
class ScheduledJob:
    job_id: str
    name: str
    cron: str       # standard 5-field cron expression, e.g. "0 9 * * 1"
    instruction: str
    created_at: str
    description: str | None = None  # BUG-11: human-readable one-liner (max 200 chars)
    agent_id: str | None = None
    runtime_id: str | None = None
    model: str | None = None
    task_type: str = "scheduled"
    requires_approval: bool = False
    tags: list[str] = field(default_factory=list)
    last_run: str | None = None
    run_count: int = 0
    enabled: bool = True
    fail_count: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.job_id,
            "job_id": self.job_id,
            "name": self.name,
            "description": self.description or "",
            "cron": self.cron,
            "schedule": self.cron,
            "instruction": self.instruction,
            "created_at": self.created_at,
            "agent_id": self.agent_id,
            "runtime_id": self.runtime_id,
            "model": self.model,
            "task_type": self.task_type,
            "requires_approval": self.requires_approval,
            "approval_gate": self.requires_approval,
            "tags": list(self.tags or []),
            "last_run": self.last_run,
            "run_count": self.run_count,
            "enabled": self.enabled,
            "status": "active" if self.enabled else "paused",
            "failures": self.fail_count,
            "fail_count": self.fail_count,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ScheduledJob":
        """Reconstruct a ScheduledJob from its as_dict() output."""
        return cls(
            job_id=d.get("job_id", d.get("id", "")),
            name=d.get("name", ""),
            description=d.get("description") or None,
            cron=d.get("cron", "0 0 * * *"),
            instruction=d.get("instruction", ""),
            created_at=d.get("created_at", ""),
            agent_id=d.get("agent_id"),
            runtime_id=d.get("runtime_id"),
            model=d.get("model"),
            task_type=d.get("task_type", "scheduled"),
            requires_approval=d.get("requires_approval", False),
            tags=d.get("tags", []),
            last_run=d.get("last_run"),
            run_count=d.get("run_count", 0),
            enabled=d.get("enabled", True),
            fail_count=int(d.get("fail_count") or 0),
        )


class AgentScheduler:
    """Register, list, trigger, and delete cron-scheduled agent jobs.

    Usage::

        sched = AgentScheduler(on_fire=lambda job: print(job.instruction))
        job = sched.create(name="daily-lint", cron="0 9 * * *",
                           instruction="Run wiki lint and report")
        sched.trigger(job.job_id)   # fire immediately (webhook-style)
    """

    def __init__(
        self,
        on_fire: Callable[[ScheduledJob], None] | None = None,
        persistence: Any | None = None,
    ) -> None:
        self._jobs: dict[str, ScheduledJob] = {}
        # Job ids whose durable row is being deleted. While the delete is awaited the
        # job is still in ``_jobs``, so a rename()/toggle() could queue an upsert that
        # the single store worker runs after the remove and writes the row back.
        self._removing: set[str] = set()
        # Deleted here, perhaps not yet in the store (packages/scheduler/sync.py must not
        # bring such a job back: a one-time job would fire twice).
        self._deleted: set[str] = set()
        # Made or edited here and not yet stored: what sync.py reads meanwhile is older.
        self._unsaved: set[str] = set()
        # Were in the store once: when such a row is gone, another process deleted it.
        self._known: set[str] = set()
        # False in a web process whose schedules the worker fires.
        self.fires_on_cron = True
        self._on_fire = on_fire
        self._aps: Any = None
        # Durable store (ScheduleStore-like: load_all/upsert/remove). Optional —
        # when None the scheduler behaves exactly as before (in-memory only).
        self._persistence = persistence
        self._store = persistence  # #505: durable store (lazy-init if None)
        # Main event loop reference — set by ``attach_main_loop()`` from the
        # FastAPI lifespan so APScheduler's background thread can schedule
        # coroutines on it via ``asyncio.run_coroutine_threadsafe`` instead of
        # ``asyncio.run`` (which would create a *new* loop that can't reach
        # Motor/aiosqlite resources bound to the main loop).
        self._main_loop: Any = None
        if _HAS_APSCHEDULER:
            self._aps = BackgroundScheduler()
            self._aps.start()
            log.info("APScheduler background scheduler started")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def create(
        self,
        *,
        name: str,
        cron: str,
        instruction: str,
        description: str | None = None,  # BUG-11
        agent_id: str | None = None,
        runtime_id: str | None = None,
        model: str | None = None,
        task_type: str = "scheduled",
        requires_approval: bool = False,
        tags: list[str] | None = None,
        run_once: bool = False,
    ) -> ScheduledJob:
        """Register a new job.  Returns the created :class:`ScheduledJob`.

        ``run_once=True`` fires the job once then auto-deletes it, preventing
        accumulation of stale one-shot agency/fix schedules.

        Dedup guard: if a job with the same ``name`` already exists the existing
        job is returned unchanged (idempotent creation).
        """
        asked = {k: v for k, v in locals().items() if k != "self"}
        # Dedup: return existing job with same name instead of creating a duplicate.
        for existing in self._jobs.values():
            if existing.name == name:
                log.debug("Scheduler dedup — %r already exists (id=%s)", name, existing.job_id)
                if not self.fires_on_cron and "run-once" in (existing.tags or []) and self._running_loop():
                    asyncio.create_task(self._create_again_if_done(existing.job_id, asked))
                return existing
        job_id = "job_" + secrets.token_hex(6)
        _tags = list(tags or [])
        if run_once and "run-once" not in _tags:
            _tags.append("run-once")
        job = ScheduledJob(
            job_id=job_id,
            name=name,
            description=description,
            cron=cron,
            instruction=instruction,
            created_at=_now(),
            agent_id=agent_id,
            runtime_id=runtime_id,
            model=model,
            task_type=task_type,
            requires_approval=requires_approval,
            tags=_tags,
        )
        self._unsaved.add(job_id)  # before sync.py can see the job
        self._jobs[job_id] = job
        self._register_aps(job)
        self._save(job)
        log.info("Scheduled job created: id=%s name=%r cron=%r", job_id, name, cron)
        return job

    def trigger(self, job_id: str) -> ScheduledJob:
        """Fire a job immediately (webhook / manual trigger)."""
        job = self._jobs.get(job_id)
        if not job:
            raise KeyError(f"Job {job_id!r} not found")
        self._fire(job_id)
        return self._jobs[job_id]

    def delete(self, job_id: str) -> bool:
        """Remove a job. Returns *True* if it existed."""
        if job_id not in self._jobs:
            return False
        del self._jobs[job_id]
        self._deleted.add(job_id)
        running = self._running_loop()
        if running is not None:
            asyncio.create_task(self._remove_persisted(job_id))
        elif self._main_loop is not None:
            # APScheduler thread: dispatch persistence delete onto the FastAPI
            # main loop so it can safely reach Motor/aiosqlite clients.
            try:
                asyncio.run_coroutine_threadsafe(
                    self._remove_persisted(job_id), self._main_loop,
                )
            except Exception:
                pass
        elif self._store is not None:
            # No event loop — delete synchronously.
            try:
                self._store.remove(job_id)
            except Exception:
                pass
        if self._aps:
            try:
                self._aps.remove_job(job_id)
            except Exception:
                pass
        log.info("Scheduled job deleted: id=%s", job_id)
        return True

    def list(self) -> list[ScheduledJob]:
        return list(self._jobs.values())

    def get(self, job_id: str) -> ScheduledJob | None:
        return self._jobs.get(job_id)

    def shutdown(self) -> None:
        if self._aps and self._aps.running:
            self._aps.shutdown(wait=False)

    def rename(self, job_id: str, *, name: str) -> ScheduledJob:
        """Update the display name of a job."""
        job = self._jobs.get(job_id)
        if not job:
            raise KeyError(f"Job {job_id!r} not found")
        job.name = name
        self._save(job)
        log.info("Job %s renamed to %r", job_id, name)
        return job

    def toggle(self, job_id: str, *, enabled: bool) -> ScheduledJob:
        """Enable or disable a job without deleting it."""
        job = self._jobs.get(job_id)
        if not job:
            raise KeyError(f"Job {job_id!r} not found")
        job.enabled = enabled
        self._save(job)
        if self._aps:
            try:
                if enabled:
                    self._aps.resume_job(job_id)
                else:
                    self._aps.pause_job(job_id)
            except Exception:
                pass
        log.info("Job %s %s", job_id, "enabled" if enabled else "paused")
        return job

    def set_on_fire(self, on_fire: Callable[[ScheduledJob], Any] | None) -> None:
        self._on_fire = on_fire

    def attach_main_loop(self, loop: Any) -> None:
        """Capture the FastAPI main event loop so APScheduler's background
        thread can dispatch coroutines back onto it.

        Without this, ``_fire`` would fall back to ``asyncio.run(coro)`` which
        spins up a *fresh* event loop in the APScheduler thread. That fresh
        loop can't see Motor/aiosqlite clients bound to the main loop, so the
        on_fire coroutine (which creates a Task in the shared store) crashes
        with ``RuntimeError: Future attached to a different loop`` — and the
        agency's 24x7 cadences silently never produce any work.
        """
        self._main_loop = loop
        log.info("Scheduler main loop attached (loop=%r)", loop)

    # ------------------------------------------------------------------
    # Async scheduling helper
    # ------------------------------------------------------------------

    @staticmethod
    def _running_loop() -> "asyncio.AbstractEventLoop | None":
        """Return the running event loop, or ``None`` when called synchronously.

        Used so persistence coroutines are only *constructed* when there is a
        loop to await them on. Constructing a coroutine and then failing to
        schedule it (the old ``try create_task / except RuntimeError`` pattern)
        leaks an un-awaited coroutine and emits a RuntimeWarning.
        """
        try:
            return asyncio.get_running_loop()
        except RuntimeError:
            return None

    # ── #505: Durable scheduler store ─────────────────────────────────────

    def attach_persistence(self, persistence: Any) -> int:
        """Attach a durable store and immediately rehydrate from it (#505).

        Called at startup once the DB is available (the scheduler itself is
        constructed at import time, before Mongo is reachable). Returns the
        number of jobs rehydrated.
        """
        self._persistence = persistence
        self._store = persistence
        return self.rehydrate()

    async def attach_persistence_async(self, persistence: Any) -> int:
        """Async variant of :meth:`attach_persistence` for callers already on
        an event loop (e.g. the FastAPI lifespan startup).

        The sync path delegates to ``asyncio.run()``, which raises and leaks a
        coroutine if invoked from a running loop. Async callers should use this
        method so hydration is awaited directly and the real count is returned.
        """
        self._persistence = persistence
        self._store = persistence
        return await self.hydrate()

    async def _ensure_store(self) -> None:
        if self._store is not None:
            return
        # Prefer the services.scheduler_store singleton (backward compat for
        # tests that inject via mod._store) and fall back to the agent-level
        # ScheduleStore when it isn't available.
        # Always use the migrated singleton path. If the singleton import or
        # init fails, log + return (caller checks self._store is None).
        # The previous try/except fallback to ScheduleStore() created a second
        # store instance, causing hydration/persistence drift.
        try:
            from packages.scheduler.store import get_scheduler_store
            self._store = get_scheduler_store()
        except Exception:  # noqa: BLE001
            log.exception("Scheduler store initialisation failed")

    def rehydrate(self) -> int:
        """Sync entry-point for attach_persistence(); delegates to hydrate().

        With no running loop (sync startup, tests) hydration runs to completion
        and the count is returned. If a loop is already running we cannot block
        on it, so hydration is scheduled as a background task and ``0`` is
        returned — constructing a coroutine for ``asyncio.run()`` here would
        raise and leak it. Async callers should use ``attach_persistence_async``
        for an awaited, accurate count.
        """
        loop = self._running_loop()
        if loop is not None:
            loop.create_task(self.hydrate())
            return 0
        return asyncio.run(self.hydrate())

    async def hydrate(self) -> int:
        """#505: Rehydrate persisted schedules on boot.

        Skips stale run-once jobs (already fired) and deletes them from the
        durable store so they don't accumulate across restarts (#844).

        Deduplicates by name: if multiple persisted jobs share the same name
        (caused by a previous bug where hydrate() loaded everything blindly),
        only the first is rehydrated; subsequent duplicates are deleted from
        the durable store. This self-heals the 1115-schedule multiplication bug
        on next restart.

        Returns the number of jobs restored from durable storage.
        """
        await self._ensure_store()
        if self._store is None:
            return 0
        try:
            docs = await _store_call(self._store.load_all)
            count = 0
            cleaned = 0
            seen_names: set[str] = set()  # name dedup — prevents schedule multiplication
            for doc in docs:
                job_id = doc.get("job_id") or doc.get("id")
                if not job_id or job_id in self._jobs:
                    continue
                name = doc.get("name", "restored-job")
                tags = doc.get("tags") or []
                run_count = doc.get("run_count", 0)
                # Skip stale run-once jobs that already fired — they lived
                # their one life and should not be rehydrated. Also delete
                # them from the durable store so they don't pile up forever.
                if "run-once" in tags and run_count > 0:
                    try:
                        await _store_call(self._store.remove, job_id)
                        cleaned += 1
                    except Exception:
                        pass
                    continue
                # Name dedup: if we already hydrated a job with this name,
                # delete this duplicate from the durable store and skip it.
                if name in seen_names:
                    try:
                        await _store_call(self._store.remove, job_id)
                        cleaned += 1
                    except Exception:
                        pass
                    log.info("Hydrate: deduplicated schedule name=%r (job_id=%s)", name, job_id)
                    continue
                seen_names.add(name)
                job = ScheduledJob(
                    job_id=job_id,
                    name=name,
                    description=doc.get("description") or None,
                    cron=doc.get("cron", "0 0 * * *"),
                    instruction=doc.get("instruction", ""),
                    created_at=doc.get("created_at", _now()),
                    agent_id=doc.get("agent_id"),
                    runtime_id=doc.get("runtime_id"),
                    model=doc.get("model"),
                    task_type=doc.get("task_type", "scheduled"),
                    requires_approval=doc.get("requires_approval", False),
                    tags=tags,
                    last_run=doc.get("last_run"),
                    run_count=run_count,
                    enabled=doc.get("enabled", True),
                    fail_count=int(doc.get("fail_count") or 0),
                )
                self._jobs[job_id] = job
                self._register_aps(job)
                count += 1
            if count:
                log.info("Hydrated %d scheduled job(s) from durable store", count)
            if cleaned:
                log.info("Cleaned %d stale/duplicate job(s) from durable store", cleaned)
            return count
        except Exception as exc:
            log.warning("Scheduler hydration failed: %s", exc)
            return 0

    @contextmanager
    def _marked_removing(self, job_id: str):
        """Mark ``job_id`` as being removed so ``_persist`` leaves its row alone."""
        self._removing.add(job_id)
        try:
            yield
        finally:
            self._removing.discard(job_id)

    def _save(self, job: ScheduledJob) -> None:
        """Store a new or edited job: on the running loop, else at once."""
        self._unsaved.add(job.job_id)
        if self._running_loop() is not None:
            asyncio.create_task(self._persist(job))
        elif self._store is not None:
            doc = job.as_dict()
            try:
                self._saved(job, doc, self._store.upsert(doc))
            except Exception as exc:  # noqa: BLE001 - save_unsaved() tries again
                log.warning("Scheduler persist failed for %s: %s", job.job_id, exc)

    def _saved(self, job: ScheduledJob, doc: dict[str, Any], stored: Any) -> None:
        """*doc* was written, unless *stored* is False or the job was edited meanwhile."""
        if stored is not False:
            self._known.add(job.job_id)
        if stored is not False and (job.name, job.enabled) == (doc["name"], doc["enabled"]):
            self._unsaved.discard(job.job_id)

    async def save_unsaved(self) -> None:
        """Try again to store the jobs whose last write failed, unless deleted elsewhere since."""
        if not self._unsaved:
            return
        rows = await _store_call(getattr(self._store, "read_all", self._store.load_all))
        if rows is None:
            return  # unreachable: nothing can be written either
        gone = self._known - {str(row.get("job_id")) for row in rows}
        for job_id in list(self._unsaved):
            job = self._jobs.get(job_id)
            if job is None or job_id in gone:
                self._unsaved.discard(job_id)  # sync.py then forgets the job
            else:
                await self._persist(job)
                if job_id in self._unsaved:
                    return  # the database is probably down; each try may wait for its timeout

    async def _persist(self, job: ScheduledJob) -> None:
        """#505: Persist a job to durable storage."""
        await self._ensure_store()
        if self._store is None:
            return
        if job.job_id in self._removing or job.job_id not in self._jobs:
            return  # being deleted, or already gone: an upsert would resurrect its row
        doc = job.as_dict()
        try:
            self._saved(job, doc, await _store_call(self._store.upsert, doc))
        except Exception as exc:
            log.warning("Scheduler persist failed for %s: %s", job.job_id, exc)

    async def _create_again_if_done(self, job_id: str, asked: dict[str, Any]) -> None:
        """The worker may have run and deleted the one-time job whose name *asked* repeats."""
        docs = await _store_call(getattr(self._store, "read_all", lambda: None))
        if docs is not None and all(doc.get("job_id") != job_id for doc in docs):
            self._deregister_and_forget(job_id)
            self.create(**asked)

    async def _persist_run(self, job: ScheduledJob) -> None:
        """Store only that the job ran: another process may just have paused or edited it."""
        await self._ensure_store()
        record = getattr(self._store, "record_run", None)
        if not inspect.isroutine(record):
            await self._persist(job)
            return
        if job.job_id in self._removing or job.job_id not in self._jobs:
            return
        try:
            await _store_call(record, job.job_id, job.last_run, job.run_count, job.fail_count)
        except Exception as exc:  # noqa: BLE001
            log.warning("Scheduler persist failed for %s: %s", job.job_id, exc)

    def _deregister_and_forget(self, job_id: str) -> None:
        """Drop a job from in-memory state and APScheduler (mirrors ``delete()``).

        Popping ``self._jobs`` keeps ``list()`` in step with what was removed,
        and deregistering from APScheduler (when it was registered in this
        process, e.g. via ``hydrate()``) stops the row lingering as a scheduled
        no-op until it fires or the process restarts.
        """
        self._jobs.pop(job_id, None)
        self._known.discard(job_id)
        if self._aps:
            try:
                self._aps.remove_job(job_id)
            except Exception:
                pass

    async def _remove_job(self, job_id: str, *, reason: str = "") -> bool:
        """Durably remove one job, then drop its in-memory + APScheduler mirrors.

        The shared removal sequence behind every ``force_cleanup()`` branch
        except the two run-once expiries — those go through
        ``_expire_run_once_orphan()`` so the delete can be made conditional on
        the row still being unfired (#1208).

        Returns True only once the durable delete actually succeeds. A failed
        delete must not be reported as a removal: the row is still live in the
        store and would reappear on the next hydration, and popping it out of
        ``self._jobs`` anyway would desync in-memory state from what's actually
        persisted. Logged at ERROR (not swallowed) so a persistent removal
        failure is visible instead of silently keeping the backlog counters at
        zero.
        """
        with self._marked_removing(job_id):
            try:
                remove_result = await _store_call(self._store.remove, job_id)
            except Exception:
                log.exception(
                    "force_cleanup: could not remove job job_id=%s%s",
                    job_id, f" ({reason})" if reason else "",
                )
                return False
            if remove_result is False:  # ScheduleStore.remove() swallows and reports
                log.error(
                    "force_cleanup: store refused to remove job job_id=%s%s",
                    job_id, f" ({reason})" if reason else "",
                )
                return False
            self._deregister_and_forget(job_id)
            return True

    async def _expire_run_once_orphan(
        self, job_id: str, name: str, *, cron: str
    ) -> bool:
        """Durably remove one **unfired** run-once row and its in-memory mirror.

        Prefers the store's conditional delete (``delete_if_unfired_run_once``)
        so a concurrent ``_fire()`` that has already incremented ``run_count``
        between ``force_cleanup()``'s snapshot read and this delete wins the
        race — the row is left for the already-fired rule instead of being
        deleted mid-flight and miscounted as expired (#1208). Stores that
        predate the conditional method fall back to an unconditional remove
        (the prior behaviour).

        Returns True only once a row was actually removed. A False means either
        the delete failed (durable-store error, logged at ERROR) or the row was
        no longer an unfired run-once — it fired first, or is already gone — and
        in every case the caller must not count it as expired.

        Also deregisters the job from APScheduler if it was registered in this
        process, mirroring ``delete()``.
        """
        conditional = getattr(self._store, "delete_if_unfired_run_once", None)
        if conditional is not None:
            with self._marked_removing(job_id):
                try:
                    deleted = await _store_call(conditional, job_id)
                except Exception:
                    log.exception(
                        "force_cleanup: conditional delete failed for orphaned "
                        "run-once job name=%r job_id=%s cron=%r", name, job_id, cron,
                    )
                    return False
                if not deleted:
                    # _fire() incremented run_count first (or the row is already
                    # gone) — leave it; the already-fired rule owns it now.
                    return False
                self._deregister_and_forget(job_id)
                return True
        return await self._remove_job(
            job_id, reason=f"orphaned run-once name={name!r} cron={cron!r}"
        )

    async def force_cleanup(self) -> dict[str, int]:
        """Force-dedup and clean stale schedules from both the durable store
        and in-memory state.

        Can be called at any time (e.g. via an admin API endpoint) to clean up
        schedule multiplication without waiting for a restart. Reads all
        documents from the store, deduplicates by name, removes stale
        run-once jobs that have already fired, and prunes corresponding
        in-memory jobs from ``self._jobs`` so ``list()`` immediately reflects
        the cleanup.

        Does NOT remove in-memory jobs that have no corresponding store
        document (e.g. freshly-created jobs that haven't been persisted yet).

        Returns a summary dict with ``deleted``, ``deduped``, and ``total`` counts.
        """
        await self._ensure_store()
        summary = {"deleted": 0, "deduped": 0, "expired": 0, "total": 0}
        if self._store is None:
            return summary
        try:
            docs = await _store_call(self._store.load_all)
            summary["total"] = len(docs)
            seen_names: set[str] = set()
            for doc in docs:
                job_id = doc.get("job_id") or doc.get("id")
                if not job_id:
                    continue
                name = doc.get("name", "restored-job")
                tags = doc.get("tags") or []
                run_count = doc.get("run_count", 0)
                cron = doc.get("cron", "")
                # Remove run-once jobs that were never going to fire.
                #
                # A one-shot is scheduled for a specific minute. If the process
                # is down at that minute, or the row is restored from the store
                # after it has passed, APScheduler's cron trigger has no future
                # match and the job never fires — so ``run_count`` stays 0 and
                # the "already fired" rule below can never reach it. Nothing
                # else could either: the name is unique, so the dedup pass
                # skips it, and it carries no "agency" tag for the stuck-task
                # rule. The row became immortal, and every new one-shot added
                # another. That is how production reached
                # ``total=1178 deleted=0 deduped=0`` — a backlog the per-tick
                # cleanup was running against and structurally unable to touch.
                #
                # 2026-08-03: the general 7-day fallback below is far too slow
                # against a live crash loop specifically because agency
                # directives (agent/agency.py _dispatch_directive) always use
                # cron="* * * * *" — an every-minute trigger gets a fresh fire
                # opportunity every 60s, so a row that's missed
                # _EVERY_MINUTE_ORPHAN_AGE_SEC/60 (~10) consecutive minutes in
                # a row without firing is dead by any reasonable operational
                # definition (this is a crash-loop containment policy, not a
                # claim that a single missed minute is permanent — see
                # _EVERY_MINUTE_ORPHAN_AGE_SEC's own docstring). Checked ahead
                # of the general rule so it only narrows (never widens) what
                # counts as dead; every other cron pattern — e.g. the
                # improvement loop's daily "0 9 * * *" low-priority fix jobs —
                # still gets the full 7-day grace period below. Excludes
                # disabled (toggle(enabled=False)) jobs, which are paused, not
                # dead, and normalizes whitespace the same way _register_aps
                # parses cron strings so "* * * * *" with incidental padding
                # still matches.
                if (
                    "run-once" in tags
                    and run_count == 0
                    and doc.get("enabled", True)
                    and cron.strip().split() == ["*", "*", "*", "*", "*"]
                    and _age_seconds(doc.get("created_at")) > _EVERY_MINUTE_ORPHAN_AGE_SEC
                ):
                    if await self._expire_run_once_orphan(job_id, name, cron=cron):
                        summary["expired"] += 1
                    continue
                # A run-once job that has not fired within a day is dead by
                # definition, so age it out. Shares the conditional-delete
                # helper with the every-minute path above so a job that starts
                # firing between this snapshot and the delete is left for the
                # already-fired rule rather than removed mid-flight (#1208).
                if (
                    "run-once" in tags
                    and run_count == 0
                    and _age_seconds(doc.get("created_at")) > _run_once_max_age_sec()
                ):
                    if await self._expire_run_once_orphan(job_id, name, cron=cron):
                        summary["expired"] += 1
                    continue
                # Remove stale run-once jobs that already fired — from
                # both the durable store and in-memory state.
                if "run-once" in tags and run_count > 0:
                    if await self._remove_job(job_id, reason="fired run-once"):
                        summary["deleted"] += 1
                    continue
                # Also remove agency tasks that have retried 10+ times — these
                # are stuck tasks (e.g. NVIDIA 410 Gone) that keep re-queuing
                # and multiplying the schedule count. After 10 retries, the
                # task is permanently stuck and should be removed.
                if run_count > 10 and "agency" in tags:
                    if await self._remove_job(job_id, reason="stuck agency task"):
                        summary["deleted"] += 1
                        log.info("Force-cleanup: removed stuck agency task name=%r (run_count=%d)", name, run_count)
                    continue
                # Name dedup — delete duplicates from store and memory.
                # The first-seen job stays; subsequent duplicates are removed.
                if name in seen_names:
                    if await self._remove_job(job_id, reason="duplicate name"):
                        summary["deduped"] += 1
                        log.info("Force-cleanup: deduplicated schedule name=%r (job_id=%s)", name, job_id)
                    continue
                seen_names.add(name)
            log.info("Force-cleanup: total=%d deleted=%d deduped=%d expired=%d",
                     summary["total"], summary["deleted"], summary["deduped"],
                     summary["expired"])
            remaining = summary["total"] - (
                summary["deleted"] + summary["deduped"] + summary["expired"]
            )
            if remaining > _BACKLOG_ALERT_THRESHOLD:
                # The count climbed past anything this deployment should hold
                # (the loop registry defines tens of schedules, not hundreds)
                # and the cleanup could not bring it down. Say so at WARNING
                # with the worst offenders, because the previous failure was
                # invisible precisely because a four-digit total was reported
                # at INFO next to two zeroes and nothing ever escalated.
                log.warning(
                    "Force-cleanup: %d schedule(s) remain after cleanup — "
                    "backlog is not draining. Top name prefixes: %s",
                    remaining, _top_prefixes(docs),
                )
        except Exception as exc:
            log.warning("Force-cleanup failed: %s", exc)
        return summary

    async def _tagged_job_ids(self, tag: str) -> tuple[set[str], bool]:
        """Ids of every job carrying ``tag``, in memory AND in the durable store.

        The durable store is read too because ``list()`` only sees what this
        process has loaded: a row that was never hydrated (or was re-persisted by
        an in-flight ``_fire``) is invisible to it yet survives into the next boot.

        Returns ``(ids, read_failed)``. A store read error still yields the
        in-memory matches, so the caller removes what it can and reports the
        rest as failed instead of skipping everything.
        """
        ids = {j.job_id for j in self._jobs.values() if tag in (j.tags or [])}
        read_failed = False
        if self._store is not None:
            try:
                docs = await _store_call(self._store.load_all)
            except Exception:
                log.exception("Scheduler: durable read failed while collecting tag %s", tag)
                docs, read_failed = [], True
            for doc in docs:
                if tag in (doc.get("tags") or []):
                    ids.add(doc.get("job_id") or doc.get("id") or "")
        ids.discard("")
        return ids, read_failed

    async def delete_by_tag(self, tag: str) -> dict[str, int]:
        """Durably remove every job carrying ``tag``; used by company teardown.

        Unlike ``delete()`` (fire and forget, store errors swallowed) each
        removal is awaited, so the summary says how many rows are really gone.
        ``failed`` > 0 means rows remain and the caller must not call it clean.
        """
        await self._ensure_store()
        ids, read_failed = await self._tagged_job_ids(tag)
        summary = {"removed": 0, "failed": 1 if read_failed else 0}
        for job_id in ids:
            if self._store is None:
                self._deregister_and_forget(job_id)
                summary["removed"] += 1
            elif await self._remove_job(job_id, reason=f"tag {tag}"):
                summary["removed"] += 1
            else:
                summary["failed"] += 1
        return summary

    async def tag_values(self, prefix: str) -> set[str]:
        """Distinct tags starting with ``prefix`` across memory and the store."""
        await self._ensure_store()
        tags = {t for j in self._jobs.values() for t in (j.tags or []) if t.startswith(prefix)}
        if self._store is not None:
            docs = await _store_call(self._store.load_all)
            for doc in docs:
                tags.update(t for t in (doc.get("tags") or []) if t.startswith(prefix))
        return tags

    async def purge_all(self) -> dict[str, int]:
        """Delete EVERY schedule from the durable store and in-memory state.

        Operator maintenance escape hatch for schedule-backlog poisoning:
        force_cleanup() only removes fired run-once jobs, >10-retry agency
        tasks, and name-duplicates — a backlog of uniquely-named rows (2,859
        in the 2026-07-03 incident) passes all three filters and keeps
        OOM-cycling the free-tier instance on every boot. Platform loops
        recreate their own schedules on demand, so a full wipe is safe;
        company cadences are re-established by their owning services.

        Returns ``{"total": <rows seen>, "deleted": <rows removed>}``.
        """
        await self._ensure_store()
        summary = {"total": 0, "deleted": 0}
        if self._store is not None:
            try:
                docs = await _store_call(self._store.load_all)
                summary["total"] = len(docs)
                for doc in docs:
                    job_id = doc.get("job_id") or doc.get("id")
                    if not job_id:
                        continue
                    await self._remove_persisted(job_id)
                    summary["deleted"] += 1
            except Exception as exc:
                log.warning("Purge-all failed while draining the store: %s", exc)
        # In-memory jobs (incl. any not yet persisted) — APScheduler entries
        # are unregistered via the normal delete() path where possible.
        for job_id in list(self._jobs):
            try:
                self.delete(job_id)
            except Exception:
                self._jobs.pop(job_id, None)
        log.info("Purge-all: total=%d deleted=%d (schedule store wiped by operator)",
                 summary["total"], summary["deleted"])
        return summary

    async def _remove_persisted(self, job_id: str) -> None:
        """#505: Remove a job from durable storage."""
        if self._store is None:
            await self._ensure_store()
        if self._store is None:
            return
        try:
            await _store_call(self._store.remove, job_id)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def adopt(self, doc: dict[str, Any]) -> None:
        """Take over a stored schedule that another process made."""
        job = ScheduledJob.from_dict(doc)
        self._jobs[job.job_id] = job
        self._register_aps(job)

    def reregister(self, job: ScheduledJob) -> None:
        """Use the job's new cron time."""
        if self._aps:
            try:
                self._aps.remove_job(job.job_id)
            except Exception:  # noqa: BLE001 - it was never registered
                log.debug("Job %s was not registered", job.job_id)
        self._register_aps(job)

    def _fire_on_cron(self, job_id: str) -> None:
        """Called at the scheduled time; the worker's scheduler does it when there is one."""
        if self.fires_on_cron:
            self._fire(job_id)

    def _register_aps(self, job: ScheduledJob) -> None:
        if not self._aps:
            return
        try:
            parts = job.cron.strip().split()
            if len(parts) != 5:
                log.warning("Invalid cron expression %r for job %s", job.cron, job.job_id)
                return
            trigger = CronTrigger(
                minute=parts[0],
                hour=parts[1],
                day=parts[2],
                month=parts[3],
                day_of_week=parts[4],
            )
            self._aps.add_job(
                self._fire_on_cron,
                trigger=trigger,
                args=[job.job_id],
                id=job.job_id,
            )
        except Exception as exc:
            log.warning("Could not register APScheduler job %s: %s", job.job_id, exc)

    def _fire(self, job_id: str) -> None:
        job = self._jobs.get(job_id)
        if not job or not job.enabled:
            return
        from packages.config.autonomy_limits import kill_switch_engaged
        if kill_switch_engaged():
            # Skipped before run-once self-deletion, so the job survives the halt.
            log.warning("kill switch engaged — not firing job %s (%s)", job_id, job.name)
            return
        job.last_run = _now()
        job.run_count += 1
        # run-once: self-destruct after first fire so one-shot tasks don't accumulate.
        if "run-once" in (job.tags or []):
            self.delete(job_id)
            log.info("run-once job %s fired and self-deleted", job_id)
        # Persist the updated last_run/run_count. When called from the
        # APScheduler thread (no running loop) prefer the captured main loop
        # so the coroutine can safely touch Motor/aiosqlite clients bound to
        # it. ``asyncio.run`` would create a fresh loop that can't reach
        # those clients and crashes with "Future attached to a different loop".
        running = self._running_loop()
        if running is not None:
            asyncio.create_task(self._persist_run(job))
        elif self._main_loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._persist_run(job), self._main_loop)
            except Exception as exc:  # pragma: no cover - defensive
                log.debug("Scheduler persist thread-safe dispatch failed: %s", exc)
        # else: no loop at all — skip async persist (same as before)
        log.info("Firing job %s (%s)", job_id, job.name)
        if self._on_fire:
            try:
                result = self._on_fire(job)
                if inspect.isawaitable(result):
                    running = self._running_loop()
                    if running is not None:
                        # Called from an async context (e.g. scheduler.trigger()
                        # invoked from a request handler) — schedule on this loop.
                        self._track_failure(job, running.create_task(result))
                    elif self._main_loop is not None:
                        # Called from APScheduler's background thread — dispatch
                        # onto the FastAPI main loop so the coroutine can safely
                        # use Motor/aiosqlite clients bound to it.
                        self._track_failure(
                            job, asyncio.run_coroutine_threadsafe(result, self._main_loop)
                        )
                    else:
                        # Last-resort fallback: only used before the lifespan
                        # wires ``attach_main_loop`` (e.g. tests). Creates a
                        # fresh loop — fine for pure-Python coroutines but will
                        # fail if the coroutine touches main-loop-bound resources.
                        asyncio.run(result)
            except Exception as exc:
                log.error("on_fire callback for job %s raised: %s", job_id, exc)
                self._record_failure(job)

    def _record_failure(self, job: ScheduledJob) -> None:
        """Count a failed run and persist it so the Schedules screen can show it."""
        job.fail_count += 1
        running = self._running_loop()
        if running is not None:
            asyncio.create_task(self._persist_run(job))
        elif self._main_loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._persist_run(job), self._main_loop)
            except Exception as exc:  # pragma: no cover - defensive
                log.debug("Scheduler persist thread-safe dispatch failed: %s", exc)

    def _track_failure(self, job: ScheduledJob, fut: Any) -> None:
        """Bump ``fail_count`` when the dispatched on_fire coroutine raises."""
        def _done(f: Any) -> None:
            try:
                failed = f.cancelled() or f.exception() is not None
            except Exception:  # pragma: no cover - defensive
                failed = True
            if failed:
                self._record_failure(job)

        fut.add_done_callback(_done)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _age_seconds(created_at: Any) -> float:
    """Seconds since ``created_at``. Unparseable or missing reads as brand new.

    Erring towards 0 matters: this value decides whether a schedule is deleted,
    so a timestamp we cannot read must never be mistaken for an ancient one.
    """
    if not isinstance(created_at, str) or not created_at:
        return 0.0
    try:
        stamp = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return 0.0
    return max(0.0, (datetime.now(timezone.utc) - stamp).total_seconds())


def _top_prefixes(docs: list[dict[str, Any]], limit: int = 5) -> str:
    """The most common ``name`` prefixes, to name the source of a backlog."""
    counts: dict[str, int] = {}
    for doc in docs:
        name = str(doc.get("name") or "unnamed")
        prefix = name.split(":", 1)[0][:40]
        counts[prefix] = counts.get(prefix, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return ", ".join(f"{prefix}={count}" for prefix, count in ranked) or "none"


# ── Singleton accessor ────────────────────────────────────────────────────────
# proxy.py owns the authoritative SCHEDULER instance and calls set_scheduler()
# during startup so other modules can retrieve it without a circular import.

_scheduler_instance: "AgentScheduler | None" = None


def set_scheduler(instance: "AgentScheduler") -> None:
    global _scheduler_instance
    _scheduler_instance = instance


def get_scheduler() -> "AgentScheduler":
    if _scheduler_instance is None:
        raise RuntimeError("Scheduler not initialised — call set_scheduler() at startup")
    return _scheduler_instance
