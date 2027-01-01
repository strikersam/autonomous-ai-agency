"""tasks/store.py — MongoDB-backed task store.

Falls back to in-memory storage when MongoDB is unavailable so the
system degrades gracefully during development.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
from typing import Any, Iterable

from pydantic import ValidationError

from tasks.models import Task, TaskStatus, TaskPriority, _coerce_ts

log = logging.getLogger("qwen-proxy")


_PRIORITY_RANK: dict[str, int] = {
    TaskPriority.URGENT.value: 3,
    TaskPriority.HIGH.value: 2,
    TaskPriority.MEDIUM.value: 1,
    TaskPriority.LOW.value: 0,
}

# How many oldest-updated pending tasks list_pending() fetches before ranking
# them by priority in Python. Large enough to cover a realistic backlog so the
# priority ordering is globally exact, small enough to bound the per-tick fetch.
_PENDING_CANDIDATE_WINDOW = int(os.environ.get("PENDING_CANDIDATE_WINDOW", "500"))

# Fields that are unbounded and append-only, so they dominate a task document's
# size (execution_log is measured at 10k+ entries / 7 MB+ on long-lived
# autonomous tasks). A list view never renders them, yet fetching them from the
# DB and validating them into Task models is what made the Task Board take ~27s
# and time out. The list endpoints pass ``include_log=False`` to project them
# out at the query, so they are never pulled off the wire in the first place.
_HEAVY_LIST_FIELDS = ("execution_log", "workflow_history")
_LIGHT_LIST_PROJECTION: dict[str, Any] = {"_id": 0, **{f: 0 for f in _HEAVY_LIST_FIELDS}}


def _strip_heavy_fields(doc: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of ``doc`` without the heavy list fields.

    The Mongo path drops them with a projection; the in-memory (SQLite/dev) path
    holds live dicts, so it must copy-and-drop rather than mutate the stored doc.
    """
    if not any(f in doc for f in _HEAVY_LIST_FIELDS):
        return doc
    return {k: v for k, v in doc.items() if k not in _HEAVY_LIST_FIELDS}


def _priority_rank(priority: Any) -> int:
    """Numeric rank for a task priority (higher = more urgent).

    Accepts an enum, its string value, or ``None`` and never raises — an
    unknown or missing priority ranks as LOW (0), so it can only ever sort a
    task *later*, never ahead of a task with a known priority.
    """
    value = getattr(priority, "value", priority)
    return _PRIORITY_RANK.get(value, 0)


def _ts_to_float(v: Any) -> float:
    """Normalise a timestamp value to a float Unix epoch.

    Handles:
      - float / int (returned as-is)
      - ISO 8601 datetime strings (e.g. '2026-07-12T18:09:19.017649+00:00')
      - numeric strings (e.g. '1783782595.99')

    Returns 0.0 on any parse failure so callers can safely compare without
    try/except. This mirrors the Task model's ``_coerce_ts`` validator but
    is used on raw DB docs before the model is constructed.
    """
    result = _coerce_ts(v)
    if isinstance(result, (int, float)):
        return float(result)
    return 0.0

# Owner id used for tasks the agency creates for itself (scheduler/playbook,
# self-healing, error-interceptor, self-bootstrap). Surfaced on every operator's
# board so autonomous work is visible, not hidden behind owner-scoping.
_AGENCY_OWNER_ID = "system"


def _is_duplicate_key_error(exc: Exception) -> bool:
    """True if *exc* is a pymongo E11000 duplicate-key error.

    Checked by class name (not ``isinstance``) so this module doesn't need
    a hard ``pymongo`` import dependency for the in-memory/no-Mongo path.
    """
    return type(exc).__name__ == "DuplicateKeyError" or "E11000" in str(exc)



# Below this many documents the thread hop costs more than the validation itself.
_VALIDATE_OFFLOAD_MIN = 200


def _readable(doc: dict[str, Any]) -> Task | None:
    """The task in *doc*, or None (logged, without its values) when the record is invalid."""
    try:
        return Task.model_validate(doc)
    except ValidationError as exc:
        log.error("Task %s skipped, its record is invalid: %s",
                  doc.get("task_id"), [(e["loc"], e["type"]) for e in exc.errors()])
        return None


def _validate_all(docs: list[dict[str, Any]]) -> list[Task]:
    """The valid tasks in *docs*: one unreadable record must not empty every list and stop dispatch."""
    return [task for task in map(_readable, docs) if task is not None]


async def _validate_tasks(docs: list[dict[str, Any]]) -> list[Task]:
    """``Task.model_validate`` over a result list, off the event loop when it is large.

    Pydantic validation is CPU-bound: ``list_all(limit=10_000)`` at boot held the loop for
    3.2 s on Render (the watchdog named ``_coerce_timestamp`` in this loop) and failed the
    health check.
    """
    if len(docs) < _VALIDATE_OFFLOAD_MIN:
        return _validate_all(docs)
    return await asyncio.to_thread(_validate_all, docs)

class TaskStore:
    """Persistent task store backed by MongoDB.

    Uses the same motor client pattern as the rest of the application.
    Falls back to an in-memory dict when no motor client is injected.
    """

    def __init__(self, db: Any = None) -> None:

        """Fail loud in production if no persistent storage is configured.

        Telegram notifications that reference a task_id with no persistent

        backing are unreachable from the dashboard AND from the bot callback

        handler, which makes the `requires_approval` gate hostile to end-users.

        Without this guard, a worker process whose DB connection fails

        silently queues notifications referencing phantom ids.

        """

        if db is None and not os.environ.get("TESTING", "").strip().lower() in ("1", "true", "yes"):

            raise RuntimeError(

                "TaskStore cannot start without a persistent backend. "

                "Set STORAGE_BACKEND + matching PATH/URL. See docs/configuration-reference.md."

            )
        """
        Args:
            db: motor AsyncIOMotorDatabase instance, or None for in-memory mode.
        """
        self._db = db
        self._mem: dict[str, dict] = {}  # fallback in-memory store
        self._mode = "mongo" if db is not None else "memory"
        if self._mode == "memory":
            log.warning("TaskStore: running in in-memory mode (no MongoDB). Data will be lost on restart.")

    @property
    def _collection(self):
        return self._db["tasks"] if self._db is not None else None

    # ── Run lease (atomic checkout) ───────────────────────────────────────────
    # Adapted from Paperclip's atomic task checkout. The web process and the
    # worker can both run a dispatcher, and /api/autonomy/tick runs tasks too.
    # The in-memory shared_state lock only covers one process, so without Redis
    # two processes could run the same task. On Mongo the lease is one document
    # per task, keyed by _id: insert-if-absent is atomic, and so is taking over
    # an expired lease. packages/runs/lease.py owns the document (Mongo, SQLite
    # and memory alike) and adds the fencing token; these methods delegate.

    def _run_lease(self):
        lease = self.__dict__.get("_run_lease_impl")
        if lease is None:
            from packages.runs.lease import RunLease
            lease = RunLease(self._db if self._mode == "mongo" else None)
            self.__dict__["_run_lease_impl"] = lease
        return lease

    @property
    def has_durable_run_lease(self) -> bool:
        """True when the run lease is shared across processes (Mongo or SQLite)."""
        return self._run_lease().durable

    async def acquire_run_lease_token(self, task_id: str, holder: str, ttl_s: float,
                                      run_id: str | None = None) -> int | None:
        """Take the run lease for *task_id*; its fencing token, or None when held elsewhere."""
        return await self._run_lease().acquire(task_id, holder, ttl_s, run_id, now=time.time())

    async def acquire_run_lease(self, task_id: str, holder: str, ttl_s: float) -> bool:
        """Take the run lease for *task_id*; False when another holder has it."""
        return await self.acquire_run_lease_token(task_id, holder, ttl_s) is not None

    async def renew_run_lease(self, task_id: str, holder: str, token: int, ttl_s: float) -> bool:
        """Extend *holder*'s lease; False once a newer token holds it."""
        return await self._run_lease().renew(task_id, holder, token, ttl_s, now=time.time())

    async def release_run_lease(self, task_id: str, holder: str, token: int | None = None) -> None:
        """Drop *holder*'s lease on *task_id*; a lease held by someone else is kept."""
        await self._run_lease().release(task_id, holder, token)

    async def _run_lease_live(self, task_id: str) -> bool:
        """True when another process still holds a live durable lease on *task_id*.

        Memory mode has no shared lease (False). A lease read that fails counts
        as not live, which keeps the reconciler's behaviour before the lease existed.
        """
        if not self.has_durable_run_lease:
            return False
        try:
            from packages.runs.lease import remaining_s

            return remaining_s(await self._run_lease().current(task_id)) > 0
        except Exception:
            log.warning("Reconciler: could not read the run lease of task %s", task_id,
                        exc_info=True)
            return False

    # ── CRUD ──────────────────────────────────────────────────────────────────

    async def create(self, task: Task) -> Task:
        """Create a task. Deduplicates by source_id if set (Charter G3).

        If a task with the same source_id already exists, returns the
        existing task instead of creating a duplicate.

        The check-then-insert below is race-prone by itself: two
        concurrent callers (e.g. the ``_autonomy_bg_cycle()`` background
        loop and an HTTP-triggered ``autonomy_tick()`` request, or two
        overlapping portfolio refreshes) can both pass the
        ``find_by_source_id`` check before either commits, producing a
        duplicate. In Mongo mode this is closed by a unique sparse index
        on ``source_id`` (created at bootstrap in ``backend/server.py``):
        a losing insert raises a duplicate-key error, which we catch and
        resolve to the winner's task, making ``create()`` atomic even
        under concurrency.
        """
        # Dedup by source_id (Autonomy Charter G3) — prevents duplicate
        # tasks when the CEO agency or webhook replays the same issue.
        if task.source_id:
            existing = await self.find_by_source_id(task.source_id)
            if existing is not None:
                return existing

        doc = task.model_dump(mode="json")
        if self._mode == "mongo":
            try:
                await self._collection.insert_one({**doc, "_id": task.task_id})
            except Exception as exc:
                # Lost a create-create race on the source_id unique index —
                # return the winner's task instead of raising, so callers
                # never see a spurious 500 for what is really a success.
                if task.source_id and _is_duplicate_key_error(exc):
                    existing = await self.find_by_source_id(task.source_id)
                    if existing is not None:
                        return existing
                raise
        else:
            self._mem[task.task_id] = doc
        return task

    async def get(self, task_id: str, owner_id: str | None = None) -> Task | None:
        """Fetch a task by ID.  If owner_id is set, enforces ownership."""
        if self._mode == "mongo":
            query: dict[str, Any] = {"task_id": task_id}
            if owner_id:
                query["owner_id"] = owner_id
            doc = await self._collection.find_one(query, {"_id": 0})
        else:
            doc = self._mem.get(task_id)
            if doc and owner_id and doc.get("owner_id") != owner_id:
                return None
        return Task.model_validate(doc) if doc else None

    async def find_by_source_id(self, source_id: str) -> Task | None:
        """Return the task previously created for an external ``source_id``
        (e.g. ``owner/repo#123``), or None. Used by issue-intake idempotency
        (Autonomy Charter G3) so replaying a webhook never duplicates a task.
        """
        if not source_id:
            return None
        if self._mode == "mongo":
            doc = await self._collection.find_one({"source_id": source_id}, {"_id": 0})
        else:
            doc = next(
                (d for d in self._mem.values() if d.get("source_id") == source_id),
                None,
            )
        return Task.model_validate(doc) if doc else None

    async def list_of_schedule(
        self, job_id: str, *, statuses: Iterable[TaskStatus] | None = None, limit: int = 50,
    ) -> list[Task]:
        """The newest tasks a recurring schedule made, newest first, without their logs."""
        query: dict[str, Any] = {"source": "scheduler", "source_run_id": job_id}
        wanted = [s.value for s in statuses or ()]
        if wanted:
            query["status"] = {"$in": wanted}
        if self._mode == "mongo":
            cursor = self._collection.find(query, _LIGHT_LIST_PROJECTION).sort("created_at", -1).limit(limit)
            docs = await cursor.to_list(length=limit)
        else:
            docs = [d for d in self._mem.values()
                    if d.get("source") == "scheduler" and d.get("source_run_id") == job_id
                    and (not wanted or d.get("status") in wanted)]
            docs.sort(key=lambda d: _ts_to_float(d.get("created_at", 0)), reverse=True)
            docs = [_strip_heavy_fields(d) for d in docs[:limit]]
        return await _validate_tasks(docs)

    async def get_with_version(self, task_id: str) -> tuple[Task | None, Any]:
        """The task and its stored ``updated_at``, for :meth:`update_if`."""
        if self._mode == "mongo":
            doc = await self._collection.find_one({"task_id": task_id}, {"_id": 0})
        else:
            doc = self._mem.get(task_id)
        return (Task.model_validate(doc), doc.get("updated_at")) if doc else (None, None)

    async def update_if(self, task: Task, version: Any) -> bool:
        """Save *task* unless someone saved it after *version* was read; says whether it was saved."""
        task.touch()
        doc = task.model_dump(mode="json")
        if self._mode == "mongo":
            done = await self._collection.replace_one(
                {"task_id": task.task_id, "updated_at": version}, {**doc, "_id": task.task_id})
            saved = done.matched_count == 1
        else:
            now = self._mem.get(task.task_id)
            saved = now is not None and now.get("updated_at") == version
            if saved:
                self._mem[task.task_id] = doc
        if saved:
            await self._after_save(task)
        return saved

    async def update(self, task: Task) -> Task:
        task.touch()
        doc = task.model_dump(mode="json")
        if self._mode == "mongo":
            await self._collection.replace_one(
                {"task_id": task.task_id},
                {**doc, "_id": task.task_id},
                upsert=True,
            )
        else:
            self._mem[task.task_id] = doc
        await self._after_save(task)
        return task

    @staticmethod
    async def _after_save(task: Task) -> None:
        if task.status is TaskStatus.DONE:
            # Every path to DONE (agent run, verifier, review autopilot, manual
            # verify) ends in a save here, so this is the one place that sees them all.
            from tasks.knowledge_capture import record_task_knowledge

            await record_task_knowledge(task)

    async def delete(self, task_id: str, owner_id: str | None = None) -> bool:
        if self._mode == "mongo":
            q: dict[str, Any] = {"task_id": task_id}
            if owner_id:
                q["owner_id"] = owner_id
            result = await self._collection.delete_one(q)
            return result.deleted_count > 0
        else:
            if task_id in self._mem:
                if owner_id and self._mem[task_id].get("owner_id") != owner_id:
                    return False
                del self._mem[task_id]
                return True
            return False

    # ── Queries ───────────────────────────────────────────────────────────────

    async def list_for_user(
        self,
        owner_id: str,
        *,
        status: TaskStatus | None = None,
        priority: TaskPriority | None = None,
        agent_id: str | None = None,
        tag: str | None = None,
        limit: int = 50,
        offset: int = 0,
        include_system: bool = True,
        include_log: bool = True,
    ) -> list[Task]:
        """List tasks for a specific user with optional filters.

        ``include_system`` (default True) also surfaces the shared autonomous
        queue (tasks the agency creates for itself with ``owner_id="system"`` —
        scheduler/playbook, self-healing, error-interceptor, self-bootstrap).
        Without this, agent-created tasks were returned by the admin/global API
        but filtered out of the owner-scoped Task Board, so the human operator
        could never see what the agents were doing.

        ``include_log`` (default True) fetches the full task document. Pass
        ``False`` from list views to project out the unbounded append-only
        fields (:data:`_HEAVY_LIST_FIELDS`) at the query, which is what keeps a
        backlog of long-lived tasks from making the board slow to load.
        """
        owner_match: Any = (
            {"$in": [owner_id, _AGENCY_OWNER_ID]} if include_system else owner_id
        )
        query: dict[str, Any] = {"owner_id": owner_match}
        if status:
            query["status"] = status.value
        if priority:
            query["priority"] = priority.value
        if agent_id:
            query["agent_id"] = agent_id
        if tag:
            query["tags"] = tag

        def _owner_ok(v: dict[str, Any]) -> bool:
            o = v.get("owner_id")
            return o == owner_id or (include_system and o == _AGENCY_OWNER_ID)

        projection = {"_id": 0} if include_log else _LIGHT_LIST_PROJECTION
        if self._mode == "mongo":
            cursor = self._collection.find(query, projection).sort("created_at", -1).skip(offset).limit(limit)
            docs = await cursor.to_list(length=limit)
        else:
            docs = [
                v for v in self._mem.values()
                if _owner_ok(v)
                and (not status or v.get("status") == status.value)
                and (not priority or v.get("priority") == priority.value)
                and (not agent_id or v.get("agent_id") == agent_id)
                and (not tag or tag in (v.get("tags") or []))
            ]
            docs.sort(key=lambda d: _ts_to_float(d.get("created_at", 0)), reverse=True)
            docs = docs[offset: offset + limit]
            docs = [_strip_heavy_fields(d) for d in docs] if not include_log else docs

        return await _validate_tasks(docs)

    async def list_all(
        self,
        *,
        status: TaskStatus | None = None,
        limit: int = 100,
        offset: int = 0,
        include_log: bool = True,
    ) -> list[Task]:
        """Admin-only: list all tasks across all users.

        ``include_log`` mirrors :meth:`list_for_user` — pass ``False`` from list
        views to project the unbounded append-only fields out at the query.
        """
        query: dict[str, Any] = {}
        if status:
            query["status"] = status.value

        projection = {"_id": 0} if include_log else _LIGHT_LIST_PROJECTION
        if self._mode == "mongo":
            cursor = self._collection.find(query, projection).sort("created_at", -1).skip(offset).limit(limit)
            docs = await cursor.to_list(length=limit)
        else:
            docs = list(self._mem.values())
            if status:
                docs = [d for d in docs if d.get("status") == status.value]
            docs.sort(key=lambda d: _ts_to_float(d.get("created_at", 0)), reverse=True)
            docs = docs[offset: offset + limit]
            docs = [_strip_heavy_fields(d) for d in docs] if not include_log else docs

        return await _validate_tasks(docs)

    async def list_pending(self, *, limit: int = 50) -> list[Task]:
        """Return tasks queued for agent execution, highest-priority first.

        Ordered by priority (urgent > high > medium > low), then half-done work, then
        tasks of a sprint, then oldest-updated. The dispatcher pulls the front of this list (often
        ``limit=1``), so ordering *is* the scheduling policy: with a pure
        ``updated_at`` sort, a freshly materialized HIGH-priority portfolio
        initiative queued behind the entire older backlog and was picked up last.
        The priority tiebreak lets urgent/high work surface ahead of stale
        low-value tasks while still draining oldest-first within each tier.
        """
        # Fetch an oldest-updated-first candidate window, then rank by priority
        # in Python. The ranking is deliberately NOT a DB-side aggregation: the
        # SQLite storage shim's aggregate() only implements $match/$sort/$limit/
        # $group and silently drops $addFields/$switch/$project, so a pipeline
        # would rank nothing there. A plain find().sort() works identically on
        # both Mongo and the shim, and Python does the priority tiebreak.
        #
        # The window covers more than ``limit`` so a high-priority task that is
        # not among the very oldest still surfaces; at the current backlog size
        # this fetches the whole pending set, so the ordering is globally exact.
        window = max(limit, _PENDING_CANDIDATE_WINDOW)
        if self._mode == "mongo":
            cursor = self._collection.find(
                {"pending_agent_run": True,
                 "status": {"$in": [TaskStatus.TODO.value, TaskStatus.IN_PROGRESS.value]}},
                {"_id": 0},
            ).sort("updated_at", 1).limit(window)
            docs = await cursor.to_list(length=window)
        else:
            docs = [
                value for value in self._mem.values()
                if value.get("pending_agent_run") is True
                and value.get("status") in {TaskStatus.TODO.value, TaskStatus.IN_PROGRESS.value}
            ]
            docs.sort(key=lambda d: _ts_to_float(d.get("updated_at", d.get("created_at", 0))))
            docs = docs[:window]
        from tasks.outage import is_continuation

        now = time.time()
        docs = [d for d in docs if not (d.get("retry_not_before") or 0) > now]
        docs.sort(key=lambda d: (
            -_priority_rank(d.get("priority")),
            # Finish what is half done first: behind a long queue its saved steps go stale.
            not is_continuation(d),
            not d.get("sprint_id"),  # planned work before the rest (agents/sprint_planner.py)
            _ts_to_float(d.get("updated_at", d.get("created_at", 0))),
        ))
        # Fill up past unreadable records, or a few of them at the front would hold every slot.
        ready: list[Task] = []
        step = max(limit, 1)
        for start in range(0, len(docs), step):
            ready += await _validate_tasks(docs[start:start + step])
            if len(ready) >= limit:
                break
        return ready[:limit]

    async def list_blocked(self, *, limit: int = 50) -> list[Task]:
        """Return BLOCKED tasks that are candidates for auto-retry."""
        if self._mode == "mongo":
            cursor = self._collection.find(
                {"status": TaskStatus.BLOCKED.value, "waiting_on_children": {"$ne": True}},
                {"_id": 0},
            ).sort("updated_at", 1).limit(limit)
            docs = await cursor.to_list(length=limit)
        else:
            docs = [
                value for value in self._mem.values()
                if value.get("status") == TaskStatus.BLOCKED.value
                and not value.get("waiting_on_children")
            ]
            docs.sort(key=lambda d: _ts_to_float(d.get("updated_at", d.get("created_at", 0))))
            docs = docs[:limit]
        return await _validate_tasks(docs)

    async def count_by_agent(
        self,
        *,
        owner_id: str | None = None,
        statuses: set[TaskStatus] | None = None,
    ) -> dict[str, int]:
        """Return task counts keyed by ``agent_id`` for the requested statuses."""
        status_values = {status.value for status in statuses} if statuses else None

        if self._mode == "mongo":
            match: dict[str, Any] = {"agent_id": {"$ne": None}}
            if owner_id is not None:
                match["owner_id"] = owner_id
            if status_values is not None:
                match["status"] = {"$in": sorted(status_values)}
            pipeline = [
                {"$match": match},
                {"$group": {"_id": "$agent_id", "count": {"$sum": 1}}},
            ]
            cursor = self._collection.aggregate(pipeline)
            if inspect.isawaitable(cursor):
                cursor = await cursor
            rows = await cursor.to_list(length=1000)
            return {
                str(row.get("_id")): int(row.get("count") or 0)
                for row in rows
                if row.get("_id")
            }

        counts: dict[str, int] = {}
        for task in self._mem.values():
            agent_id = task.get("agent_id")
            if not agent_id:
                continue
            if owner_id is not None and task.get("owner_id") != owner_id:
                continue
            if status_values is not None and task.get("status") not in status_values:
                continue
            counts[str(agent_id)] = counts.get(str(agent_id), 0) + 1
        return counts

    async def count_for_user(self, owner_id: str, *, include_system: bool = True) -> dict[str, int]:
        """Return counts per status for a user's tasks.

        Mirrors ``list_for_user``: by default also counts the shared autonomous
        queue (``owner_id="system"``) so the board column badges match the rows.
        """
        owner_match: Any = (
            {"$in": [owner_id, _AGENCY_OWNER_ID]} if include_system else owner_id
        )
        if self._mode == "mongo":
            pipeline = [
                {"$match": {"owner_id": owner_match}},
                {"$group": {"_id": "$status", "count": {"$sum": 1}}},
            ]
            cursor = self._collection.aggregate(pipeline)
            if inspect.isawaitable(cursor):
                cursor = await cursor
            result = await cursor.to_list(length=20)
            return {r["_id"]: r["count"] for r in result}
        else:
            counts: dict[str, int] = {}
            for v in self._mem.values():
                o = v.get("owner_id")
                if o == owner_id or (include_system and o == _AGENCY_OWNER_ID):
                    s = v.get("status", "todo")
                    counts[s] = counts.get(s, 0) + 1
            return counts

    async def count_all(self) -> dict[str, int]:
        """Admin-only: counts per status across every owner (mirrors ``list_all``)."""
        if self._mode == "mongo":
            cursor = self._collection.aggregate([{"$group": {"_id": "$status", "count": {"$sum": 1}}}])
            if inspect.isawaitable(cursor):
                cursor = await cursor
            result = await cursor.to_list(length=20)
            return {r["_id"]: r["count"] for r in result}
        counts: dict[str, int] = {}
        for v in self._mem.values():
            s = v.get("status", "todo")
            counts[s] = counts.get(s, 0) + 1
        return counts

    async def count_queued(self, owner_id: str | None = None) -> int:
        """In progress tasks that wait for an agent (sent back for rework, approved, reopened).

        They keep the status ``in_progress`` until an agent takes them. Tasks at the approval
        gate wait too. Same owners as :meth:`count_for_user` (``None`` = every owner).
        """
        query: dict[str, Any] = {
            "status": TaskStatus.IN_PROGRESS.value,
            "rerun_requested": {"$ne": True},
            "$or": [
                {"pending_agent_run": True},
                {"requires_approval": True, "execution_approved": {"$ne": True}},
            ],
        }
        owners = None if owner_id is None else [owner_id, _AGENCY_OWNER_ID]
        if owners is not None:
            query["owner_id"] = {"$in": owners}
        if self._mode == "mongo":
            return await self._collection.count_documents(query)
        return sum(
            1 for v in self._mem.values()
            if v.get("status") == TaskStatus.IN_PROGRESS.value
            and not v.get("rerun_requested")
            and (v.get("pending_agent_run") is True
                 or (v.get("requires_approval") and not v.get("execution_approved")))
            and (owners is None or v.get("owner_id") in owners)
        )

    async def get_due_soon(self, within_hours: int = 24) -> list[Task]:
        """Return tasks due within the next N hours (any user)."""
        deadline = time.time() + within_hours * 3600
        if self._mode == "mongo":
            cursor = self._collection.find(
                {"due_date": {"$lte": deadline, "$ne": None}, "status": {"$nin": ["done"]}},
                {"_id": 0},
            ).sort("due_date", 1).limit(20)
            docs = await cursor.to_list(length=20)
        else:
            docs = [
                v for v in self._mem.values()
                if v.get("due_date") and v["due_date"] <= deadline and v.get("status") != "done"
            ]
            docs.sort(key=lambda d: _ts_to_float(d.get("due_date", 0)))
            docs = docs[:20]
        return await _validate_tasks(docs)

    async def count_awaiting_approval(self, owner_id: str | None = None) -> dict[str, int]:
        """Counts per status of tasks at the pre-execution gate, uncapped.

        Same match as :meth:`list_awaiting_approval`; *owner_id* narrows it to
        one owner (``None`` = every owner, for admins).
        """
        runnable = [TaskStatus.TODO.value, TaskStatus.IN_PROGRESS.value]
        if self._mode == "mongo":
            match: dict[str, Any] = {
                "requires_approval": True,
                "execution_approved": {"$ne": True},
                "status": {"$in": runnable},
            }
            if owner_id is not None:
                match["owner_id"] = owner_id
            cursor = self._collection.aggregate([
                {"$match": match},
                {"$group": {"_id": "$status", "count": {"$sum": 1}}},
            ])
            if inspect.isawaitable(cursor):
                cursor = await cursor
            result = await cursor.to_list(length=20)
            return {r["_id"]: r["count"] for r in result}
        counts: dict[str, int] = {}
        for v in self._mem.values():
            if (
                v.get("requires_approval")
                and not v.get("execution_approved")
                and v.get("status", "todo") in runnable
                and (owner_id is None or v.get("owner_id") == owner_id)
            ):
                st = v.get("status", "todo")
                counts[st] = counts.get(st, 0) + 1
        return counts

    async def list_awaiting_approval(self, *, limit: int = 50) -> list[Task]:
        """Return tasks parked at the pre-execution approval gate (any user).

        A task is awaiting approval when ``requires_approval`` is set, no human
        has approved it yet, and it is still runnable (todo/in_progress) — i.e.
        the dispatcher parked it and it needs a decision before the agent runs.
        """
        runnable = [TaskStatus.TODO.value, TaskStatus.IN_PROGRESS.value]
        if self._mode == "mongo":
            cursor = self._collection.find(
                {
                    "requires_approval": True,
                    "execution_approved": {"$ne": True},
                    "status": {"$in": runnable},
                },
                {"_id": 0},
            ).sort("created_at", -1).limit(limit)
            docs = await cursor.to_list(length=limit)
        else:
            docs = [
                v for v in self._mem.values()
                if v.get("requires_approval")
                and not v.get("execution_approved")
                and v.get("status", "todo") in runnable
            ]
            docs.sort(key=lambda d: _ts_to_float(d.get("created_at", 0)), reverse=True)
            docs = docs[:limit]
        return await _validate_tasks(docs)


    async def reconcile_stranded_tasks(
        self,
        *,
        active_task_ids: set[str] | None = None,
        stale_threshold_s: float = 300.0,
        auto_retry_cap: int | None = None,
    ) -> int:
        """Reset tasks that are stuck IN_PROGRESS but no longer actively executing.

        A task is considered "stranded" when all of these are true:
        - status is IN_PROGRESS and pending_agent_run is False (execution was claimed)
        - task_id is NOT in active_task_ids (not currently executing in this process)
        - updated_at is older than stale_threshold_s (execution didn't complete)

        This handles crash-recovery: after a server restart the in-memory claim
        set is empty, so all mid-flight tasks are eligible for re-queue.

        Returns the number of tasks reconciled.
        """
        import time as _time
        if auto_retry_cap is None:
            try:
                auto_retry_cap = int(os.environ.get("TASK_AUTO_RETRY_MAX", "5"))
            except (TypeError, ValueError):
                auto_retry_cap = 5
        active = active_task_ids or set()
        cutoff = _time.time() - stale_threshold_s

        # Tasks parked at the pre-execution approval gate are excluded here and
        # in the TODO pass below: the gate deliberately clears pending_agent_run
        # (whatever the status) until a human approves, so they are not stranded.
        if self._mode == "mongo":
            cursor = self._collection.find(
                {
                    "status": TaskStatus.IN_PROGRESS.value,
                    "pending_agent_run": False,
                    "waiting_on_children": {"$ne": True},
                    "updated_at": {"$lt": cutoff},
                    "$or": [
                        {"requires_approval": {"$ne": True}},
                        {"execution_approved": True},
                    ],
                },
                {"_id": 0},
            )
            stranded = await cursor.to_list(length=500)
        else:
            stranded = [
                v for v in self._mem.values()
                if v.get("status") == TaskStatus.IN_PROGRESS.value
                and v.get("pending_agent_run") is False
                and _ts_to_float(v.get("updated_at", 0)) < cutoff
                and not v.get("waiting_on_children")
                and not (v.get("requires_approval") and not v.get("execution_approved"))
            ]

        reconciled = 0
        for doc in stranded:
            task_id = doc.get("task_id") or doc.get("_id")
            if not task_id or task_id in active:
                continue
            if await self._run_lease_live(task_id):
                # Running in another process (worker or web): its heartbeat keeps the lease.
                log.info("Reconciler: task %s still holds a live run lease; not re-queuing", task_id)
                continue
            if int(doc.get("auto_retry_count") or 0) >= auto_retry_cap:
                log.warning(
                    "Reconciler: not re-queuing stranded IN_PROGRESS task %s "
                    "(auto_retry_count=%d already at cap=%d; leaves it stranded "
                    "to avoid a reconciler-overrides-cap retry storm)",
                    task_id, int(doc.get("auto_retry_count") or 0), auto_retry_cap,
                )
                continue

            task = _readable(doc)
            if task is None:
                continue
            task.status = TaskStatus.TODO
            task.pending_agent_run = True
            # Count the retry, or the cap above never trips.
            task.auto_retry_count = int(doc.get("auto_retry_count") or 0) + 1
            task.add_log(
                f"Task re-queued by reconciler (was stranded IN_PROGRESS for "
                f">{stale_threshold_s:.0f}s without completion)",
                event_type="reconciled",
                actor="system:reconciler",
                task_status=TaskStatus.TODO,
            )
            await self.update(task)
            reconciled += 1
            log.warning(
                "Reconciler: re-queued stranded task %s (stale for >%.0fs)",
                task_id, stale_threshold_s,
            )

        # Second pass: TODO tasks that were never queued for an agent run
        # (pending_agent_run=False). These are stranded the moment they exist —
        # the dispatcher only picks up pending_agent_run=True — so re-queue them
        # regardless of staleness (CodeRabbit #724). Tasks parked at the
        # pre-execution approval gate are NOT stranded: the gate deliberately
        # clears pending_agent_run until a human approves, and re-queuing them
        # here made the dispatcher re-park them and re-send the Telegram
        # approval notification on every reconcile cycle.
        if self._mode == "mongo":
            cursor = self._collection.find(
                {
                    "status": TaskStatus.TODO.value,
                    "pending_agent_run": False,
                    "waiting_on_children": {"$ne": True},
                    "$or": [
                        {"requires_approval": {"$ne": True}},
                        {"execution_approved": True},
                    ],
                },
                {"_id": 0},
            )
            unqueued_todo = await cursor.to_list(length=500)
        else:
            unqueued_todo = [
                v for v in self._mem.values()
                if v.get("status") == TaskStatus.TODO.value
                and v.get("pending_agent_run") is False
                and not v.get("waiting_on_children")
                and not (v.get("requires_approval") and not v.get("execution_approved"))
            ]

        for doc in unqueued_todo:
            task_id = doc.get("task_id") or doc.get("_id")
            if not task_id or task_id in active:
                continue
            task = _readable(doc)
            if task is None:
                continue
            task.pending_agent_run = True
            task.add_log(
                "Task re-queued by reconciler (TODO was never queued for an agent run)",
                event_type="reconciled",
                actor="system:reconciler",
                task_status=TaskStatus.TODO,
            )
            await self.update(task)
            reconciled += 1
            log.info("Reconciler: re-queued unqueued TODO task %s", task_id)

        # Third pass (PR #923): FAILED tasks that haven't exceeded the auto-retry
        # cap. Previously, once a task hit FAILED status it was permanently stuck
        # (pending_agent_run=False, never picked up by the dispatcher). This meant
        # every transient failure (LLM timeout, NVIDIA 410, brain connection error
        # that slipped through) permanently killed the task. Now we re-queue FAILED
        # tasks that are under the retry cap so they get another chance after the
        # backend recovers. Tasks that have hit the cap stay FAILED (operator must
        # manually re-queue or delete them).
        #
        # PR #936: MIN_RETRY_AGE_S gate — don't re-queue a FAILED task until it
        # has been FAILED for at least 120s. Without this gate, the reconciler
        # re-queues failed tasks instantly, the dispatcher picks them up, they
        # fail again (e.g. brain is down), and the cycle repeats every few
        # seconds — saturating the CPU and making login time out. The 120s
        # cooldown gives the brain/provider time to recover between retries.
        import time as _retry_time
        MIN_RETRY_AGE_S = 120
        now_s = _retry_time.time()

        if self._mode == "mongo":
            cursor = self._collection.find(
                {"status": TaskStatus.FAILED.value},
                {"_id": 0},
            )
            failed_docs = await cursor.to_list(length=500)
        else:
            failed_docs = [
                v for v in self._mem.values()
                if v.get("status") == TaskStatus.FAILED.value
            ]

        for doc in failed_docs:
            task_id = doc.get("task_id") or doc.get("_id")
            if not task_id or task_id in active:
                continue
            retry_count = int(doc.get("auto_retry_count") or 0)
            if retry_count >= auto_retry_cap:
                continue  # at cap — leave FAILED, operator must intervene

            # Age gate: don't re-queue a FAILED task until it has cooled down.
            # This breaks the fail → re-queue → fail → re-queue hot loop that
            # saturates the CPU when the brain is down.
            updated_at = doc.get("updated_at")
            if updated_at is not None:
                # Normalise: updated_at may be a float timestamp OR an ISO 8601
                # datetime string (depending on which code path wrote it). The
                # raw doc comes from Mongo/sqlite before the Task model's
                # _coerce_ts validator runs, so we must handle both here.
                age_s = now_s - _ts_to_float(updated_at)
                # Back off with each retry (2 min, 4, 8, … capped at 4 h).
                if age_s < min(MIN_RETRY_AGE_S * 2 ** retry_count, 4 * 3600):
                    continue  # too soon — let the brain recover first

            task = _readable(doc)
            if task is None:
                continue
            task.status = TaskStatus.TODO
            task.pending_agent_run = True
            # Count the retry, or the cap above never trips: production re-ran
            # the same two FAILED tasks every ~10 min at "retry 0/5" (2026-10-04).
            task.auto_retry_count = retry_count + 1
            task.add_log(
                f"Task re-queued by reconciler (was FAILED, auto_retry_count={retry_count} < cap={auto_retry_cap})",
                event_type="reconciled",
                actor="system:reconciler",
                task_status=TaskStatus.TODO,
            )
            await self.update(task)
            reconciled += 1
            log.info("Reconciler: re-queued FAILED task %s (retry %d/%d)", task_id, retry_count, auto_retry_cap)

        if reconciled:
            log.info("Reconciler: reset %d stranded task(s) to TODO/pending", reconciled)
        return reconciled


_global_store: TaskStore | None = None


def get_task_store() -> TaskStore:
    """Get or create the global task store instance."""
    global _global_store
    if _global_store is None:
        _global_store = TaskStore()
    return _global_store


def set_task_store(store: TaskStore) -> None:
    """Set the global task store instance (e.g., during app startup with MongoDB)."""
    global _global_store
    _global_store = store
