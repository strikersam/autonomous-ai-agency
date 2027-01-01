"""FastAPI routes for the task workflow system."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
import weakref
from typing import Any
from collections.abc import Mapping
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response

from packages.runs.tree import stop_task
from tasks.models import (
    ApprovalRequest,
    ClarifyRequest,
    CommentAddRequest,
    ExecutionApprovalRequest,
    FollowUpRequest,
    Task,
    TaskCreateRequest,
    TaskPriority,
    TaskStatus,
    TaskUpdateRequest,
    VerificationRequest,
    inherit_goal,
)
from services.process_role import worker_does_the_work
from tasks.midrun import arm_run
from tasks.service import TaskRuleError, TaskWorkflowService
from tasks.service import TaskExecutionCoordinator
from tasks.store import TaskStore, get_task_store
from tasks.verification import TaskVerification
log = logging.getLogger("qwen-proxy")


# Single-flight TTL upper bound (AGENTS.md: all config from env vars).
# Override via TASKS_MAX_CACHE_TTL_SEC; default 3600s (1 hour cap).
try:
    _MAX_CACHE_TTL_SEC: float = float(os.environ.get("TASKS_MAX_CACHE_TTL_SEC", "3600"))
    if not (0 < _MAX_CACHE_TTL_SEC < float("inf")):
        raise ValueError("out of range")
except (TypeError, ValueError):
    log.warning("TASKS_MAX_CACHE_TTL_SEC invalid; defaulting to 3600s")
    _MAX_CACHE_TTL_SEC = 3600.0


def _safe_ttl(name: str, default: float) -> float:
    """Tolerant TTL env-var parser.

    Returns the env-var value when it parses to a positive float ≤ the env-tunable
    cap (``_MAX_CACHE_TTL_SEC``); otherwise logs a warning and returns *default*.
    Avoids operator-mistake footguns: ``float("abc")`` raising at module import
    (= 5xx on every endpoint), zero disabling the cache (MongoDB stampede),
    negative numbers inverting the comparison (cache never hits), ``nan`` silently
    disabling caching, ``inf`` letting the cache dict grow unbounded, and operators
    typing huge values (e.g. 99999) by accident.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        log.warning("Env var %s=%r is not numeric; using default %s", name, raw, default)
        return default
    if not math.isfinite(value) or value <= 0 or value > _MAX_CACHE_TTL_SEC:
        log.warning(
            "Env var %s=%s must be a finite positive number ≤ %s; using default %s",
            name, value, _MAX_CACHE_TTL_SEC, default,
        )
        return default
    return value


# Default 8s; override via TASKS_LIST_ALL_CACHE_TTL_SEC. Single-flight TTL absorbs
# dashboard refresh bursts (N concurrent admin tabs hit one MongoDB query).
_LIST_ALL_CACHE: dict = {}
_LIST_ALL_CACHE_TTL: float = _safe_ttl("TASKS_LIST_ALL_CACHE_TTL_SEC", 8.0)

# User-scoped task list cache (board column views). Same 8s default;
# override via TASKS_LIST_USER_CACHE_TTL_SEC.
_LIST_USER_CACHE: dict = {}
_LIST_USER_CACHE_TTL: float = _safe_ttl("TASKS_LIST_USER_CACHE_TTL_SEC", 8.0)

# One lock per distinct list query, alive while a request holds it. Equal requests
# share one database read; different ones do not wait for each other: a board reads
# a page per column, and one lock for all made the last ones time out (2026-12-24).
_LIST_LOCKS: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

# Task counts cache — cheap aggregation but called on every board render.
_COUNTS_CACHE: dict = {}
_COUNTS_CACHE_TTL: float = _safe_ttl("TASKS_COUNTS_CACHE_TTL_SEC", 8.0)
_COUNTS_CACHE_LOCK: asyncio.Lock | None = None


def _list_lock(cache_key: str) -> asyncio.Lock:
    lock = _LIST_LOCKS.get(cache_key)
    if lock is None:
        lock = _LIST_LOCKS[cache_key] = asyncio.Lock()
    return lock


def _get_counts_lock() -> asyncio.Lock:
    global _COUNTS_CACHE_LOCK
    if _COUNTS_CACHE_LOCK is None:
        _COUNTS_CACHE_LOCK = asyncio.Lock()
    return _COUNTS_CACHE_LOCK


def _evict_stale(cache: dict, ttl: float) -> None:
    """Remove expired cache entries to prevent unbounded dict growth."""
    now = time.monotonic()
    stale = [k for k, v in list(cache.items()) if now - v["ts"] >= ttl]
    for k in stale:
        cache.pop(k, None)


def _invalidate_task_caches(*, user_id: str | None = None) -> None:
    """Clear task caches on mutation so the board shows fresh data.

    When *user_id* is set, only that user's entries are evicted from the
    per-user caches; other users' boards stay warm. The global admin cache
    (_LIST_ALL_CACHE) is always cleared.
    """
    _LIST_ALL_CACHE.clear()
    _COUNTS_CACHE.pop("counts:__all__", None)
    if user_id:
        # Only evict entries belonging to the mutating user.
        # Cache keys: list_user:{owner_id}:... or counts:{owner_id}
        uid = user_id
        for cache in (_LIST_USER_CACHE, _COUNTS_CACHE):
            stale = [
                k for k in list(cache.keys())
                if k.startswith(f"list_user:{uid}:") or k == f"counts:{uid}"
            ]
            for k in stale:
                cache.pop(k, None)
    else:
        _LIST_USER_CACHE.clear()
        _COUNTS_CACHE.clear()


task_router = APIRouter(prefix="/api/tasks", tags=["tasks"])


async def _current_user(request: Request) -> Any:
    # Fast path: JWTAuthMiddleware has already validated the token and stored
    # the user dict in request.state.user.
    user = getattr(request.state, "user", None)
    if user is not None:
        return user
    # Slow path: re-verify the Bearer token directly using the same V3_JWT_SECRET
    # that JWTAuthMiddleware uses.  The old approach (importing backend.server.
    # get_current_user) used a different JWT_SECRET and always raised 401.
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth[:7].lower() == "bearer " else request.headers.get("x-api-key", "").strip()
    if token:
        try:
            from tokens import verify_token
            payload = verify_token(token, token_type="access")
            if payload:
                return {
                    "email": payload.get("email"),
                    "_id": payload.get("sub"),
                    "name": payload.get("name"),
                    "role": payload.get("role", "user"),
                }
        except Exception as exc:
            log.warning("Token verification error: %s", exc)
    raise HTTPException(status_code=401, detail="Not authenticated")


def _get_store(_: Request) -> TaskStore:
    return get_task_store()


def _get_workflow(request: Request) -> TaskWorkflowService:
    return TaskWorkflowService(store=_get_store(request))


def _queue_task_execution(background_tasks: BackgroundTasks, request: Request, task_id: str) -> None:
    """Run a saved, queued task now; with a separate worker, its next look at the queue does."""
    if worker_does_the_work():
        return
    background_tasks.add_task(
        TaskExecutionCoordinator(
            store=_get_store(request),
            workflow=_get_workflow(request),
            workspace_root=str(Path(__file__).resolve().parent.parent),
        ).execute,
        task_id,
    )


def _is_admin(user: Any) -> bool:
    if isinstance(user, Mapping):
        return user.get("role", "user") == "admin"
    return getattr(user, "role", getattr(user, "get", lambda k, d=None: d)("role", "user")) == "admin"


def _user_id(user: Any) -> str:
    if isinstance(user, Mapping):
        return str(user.get("_id") or user.get("id") or user.get("email") or "unknown")
    return str(getattr(user, "_id", None) or getattr(user, "id", None) or getattr(user, "email", "unknown"))


async def _load_task(request: Request, task_id: str, user: Any) -> tuple[Task, TaskStore, str]:
    store = _get_store(request)
    owner_id = None if _is_admin(user) else _user_id(user)
    task = await store.get(task_id, owner_id=owner_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return task, store, _user_id(user)


@task_router.post("/", status_code=201)
async def create_task(body: TaskCreateRequest, request: Request, user: Any = Depends(_current_user)) -> dict[str, Any]:
    workflow = _get_workflow(request)
    task = Task(
        owner_id=_user_id(user),
        title=body.title,
        description=body.description,
        prompt=body.prompt,
        agent_id=body.agent_id,
        runtime_id=body.runtime_id,
        model_preference=body.model_preference,
        priority=body.priority,
        task_type=body.task_type,
        tags=body.tags,
        due_date=body.due_date,
        requires_approval=body.requires_approval,
        status=body.status,
        story_points=body.story_points,
        sprint_id=body.sprint_id,
        review_reason="Created in review lane" if body.status is TaskStatus.IN_REVIEW else None,
        goal=body.goal,
    )
    if body.parent_task_id:
        # Owner-scoped like every other read here: a user can only nest under
        # a task they could open themselves.
        parent, _, _ = await _load_task(request, body.parent_task_id, user)
        inherit_goal(task, parent)
    try:
        await workflow.create_task(task, actor=_user_id(user))
    except TaskRuleError as exc:
        raise HTTPException(status_code=400, detail=exc.user_message) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid task request") from exc
    _invalidate_task_caches(user_id=_user_id(user))
    return {"task": task.as_dict()}


_ALL_IN_REVIEW = 10_000


def _reviewer(task: Task) -> dict[str, str]:
    """Who decides about finished work: ``review_by`` is "agency" when nobody has to approve it."""
    if task.status is not TaskStatus.IN_REVIEW:
        return {}
    from tasks.review_autopilot import agency_reviews

    return {"review_by": "agency" if agency_reviews(task) else "person"}


def _gated(task: Task) -> dict[str, str]:
    """Who decides whether a parked task may run: ``approval_by`` is "agency" while the reviewer does.

    Needs the task's log, which the board's lists leave out.
    """
    from packages.config.autonomy_limits import kill_switch_engaged
    from tasks.approval_notice import awaits_execution_approval
    from tasks.service import reviewer_decides

    if not awaits_execution_approval(task):
        return {}
    return {"approval_by": "agency" if reviewer_decides(task) and not kill_switch_engaged() else "person"}


def _listed(task: Task) -> dict[str, Any]:
    """A task for a list: without its log, which can be megabytes."""
    return {**{k: v for k, v in task.as_dict().items() if k != "execution_log"}, **_reviewer(task)}


@task_router.get("/")
async def list_tasks(
    request: Request,
    status: TaskStatus | None = None,
    priority: TaskPriority | None = None,
    agent_id: str | None = None,
    tag: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: Any = Depends(_current_user),
) -> dict[str, Any]:
    store = _get_store(request)
    owner_id = _user_id(user)

    if _is_admin(user):
        cache_key = f"list_all:{status}:{limit}:{offset}"
        cached = _LIST_ALL_CACHE.get(cache_key)
        if cached and time.monotonic() - cached["ts"] < _LIST_ALL_CACHE_TTL:
            tasks = cached["tasks"]
        else:
            async with _list_lock(cache_key):
                cached = _LIST_ALL_CACHE.get(cache_key)
                if cached and time.monotonic() - cached["ts"] < _LIST_ALL_CACHE_TTL:
                    tasks = cached["tasks"]
                else:
                    tasks = await store.list_all(status=status, limit=limit, offset=offset, include_log=False)
                    _LIST_ALL_CACHE[cache_key] = {"tasks": tasks, "ts": time.monotonic()}
                    _evict_stale(_LIST_ALL_CACHE, _LIST_ALL_CACHE_TTL)
    else:
        cache_key = f"list_user:{owner_id}:{status}:{priority}:{agent_id}:{tag}:{limit}:{offset}"
        cached = _LIST_USER_CACHE.get(cache_key)
        if cached and time.monotonic() - cached["ts"] < _LIST_USER_CACHE_TTL:
            tasks = cached["tasks"]
        else:
            async with _list_lock(cache_key):
                cached = _LIST_USER_CACHE.get(cache_key)
                if cached and time.monotonic() - cached["ts"] < _LIST_USER_CACHE_TTL:
                    tasks = cached["tasks"]
                else:
                    tasks = await store.list_for_user(
                        owner_id,
                        status=status,
                        priority=priority,
                        agent_id=agent_id,
                        tag=tag,
                        limit=limit,
                        offset=offset,
                        include_log=False,
                    )
                    _LIST_USER_CACHE[cache_key] = {"tasks": tasks, "ts": time.monotonic()}
                    _evict_stale(_LIST_USER_CACHE, _LIST_USER_CACHE_TTL)
    # The heavy append-only fields (execution_log at 10k+ entries / 7 MB+, plus
    # workflow_history) are already projected out at the DB query via
    # ``include_log=False`` above, so they were never fetched or deserialized —
    # that projection is what fixed the ~27s load / timeout. The comprehension
    # below is a cheap belt-and-suspenders drop in case a cached Task predates
    # the projection. Full log is available on GET /{task_id}.
    return {"tasks": [_listed(task) for task in tasks]}


async def _count_agency_reviews(store: TaskStore, owner_id: str | None) -> int:
    from tasks.review_autopilot import agency_reviews

    wanted: dict[str, Any] = {"status": TaskStatus.IN_REVIEW, "limit": _ALL_IN_REVIEW, "include_log": False}
    tasks = await (store.list_all(**wanted) if owner_id is None else store.list_for_user(owner_id, **wanted))
    count = 0
    for n, task in enumerate(tasks):
        count += agency_reviews(task)
        if n % 20 == 19:
            await asyncio.sleep(0)  # let other requests through
    return count


@task_router.get("/counts")
async def task_counts(request: Request, user: Any = Depends(_current_user)) -> dict[str, Any]:
    """Tasks per status, over the same set ``GET /`` lists (admins: every owner).

    The list is paginated; boards and the dashboard read their totals here so
    they are not capped at the page size. ``awaiting_approval`` counts, per
    status, the tasks at the pre-execution gate (uncapped, unlike
    ``/awaiting-approval``), so views can move them out of their status.
    ``queued`` is how many of the ``in_progress`` tasks still wait for an agent,
    ``agency_reviews`` how many ``in_review`` ones the agency decides about itself.
    """
    is_admin = _is_admin(user)
    owner_id = _user_id(user)
    cache_key = "counts:__all__" if is_admin else f"counts:{owner_id}"
    cached = _COUNTS_CACHE.get(cache_key)
    if cached and time.monotonic() - cached["ts"] < _COUNTS_CACHE_TTL:
        return cached["body"]
    async with _get_counts_lock():
        cached = _COUNTS_CACHE.get(cache_key)
        if cached and time.monotonic() - cached["ts"] < _COUNTS_CACHE_TTL:
            return cached["body"]
        store = _get_store(request)
        counts = await (store.count_all() if is_admin else store.count_for_user(owner_id))
        gated = await store.count_awaiting_approval(None if is_admin else owner_id)
        waiting = await store.count_queued(None if is_admin else owner_id)
        queued = max(0, waiting - gated.get(TaskStatus.IN_PROGRESS.value, 0))
        body = {"counts": counts, "awaiting_approval": gated, "queued": queued,
                "agency_reviews": await _count_agency_reviews(store, None if is_admin else owner_id)}
        _COUNTS_CACHE[cache_key] = {"body": body, "ts": time.monotonic()}
        _evict_stale(_COUNTS_CACHE, _COUNTS_CACHE_TTL)
        return body


@task_router.get("/due-soon")
async def tasks_due_soon(request: Request, within_hours: int = 24, user: Any = Depends(_current_user)) -> dict[str, Any]:
    tasks = await _get_store(request).get_due_soon(within_hours)
    if not _is_admin(user):
        uid = _user_id(user)
        tasks = [task for task in tasks if task.owner_id == uid]
    # Exclude execution_log from list view — it can be 10k+ entries per task
    # (7 MB+ response, 27s load time). Full log is available on GET /{task_id}.
    return {"tasks": [_listed(task) for task in tasks]}


@task_router.get("/awaiting-approval")
async def tasks_awaiting_approval(request: Request, user: Any = Depends(_current_user)) -> dict[str, Any]:
    """Tasks parked at the pre-execution approval gate (Autonomy Charter Gate Matrix).

    Admins see gated tasks from every owner — including system-created ones
    (e.g. trend scoping's ``system:trend-scoping``) that the paginated board
    list can miss. Non-admins see only their own.
    """
    tasks = await _get_store(request).list_awaiting_approval()
    if not _is_admin(user):
        uid = _user_id(user)
        tasks = [task for task in tasks if task.owner_id == uid]
    return {"tasks": [{**_listed(task), **_gated(task)} for task in tasks]}


@task_router.get("/{task_id}")
async def get_task(task_id: str, request: Request, user: Any = Depends(_current_user)) -> dict[str, Any]:
    task, _, _ = await _load_task(request, task_id, user)
    return {"task": {**task.as_dict(), **_reviewer(task), **_gated(task)}}


@task_router.patch("/{task_id}")
async def update_task(task_id: str, body: TaskUpdateRequest, request: Request, user: Any = Depends(_current_user)) -> dict[str, Any]:
    task, store, actor = await _load_task(request, task_id, user)
    workflow = _get_workflow(request)
    updates = body.model_dump(exclude_none=True)
    # For these, an explicit null means "none"; for the others it means "leave as is".
    updates.update({k: None for k in ("story_points", "sprint_id")
                    if k in body.model_fields_set and getattr(body, k) is None})

    if "title" in updates:
        task.title = updates["title"]
    if "description" in updates:
        task.description = updates["description"]
    if "prompt" in updates:
        task.prompt = updates["prompt"]
    if "runtime_id" in updates:
        task.runtime_id = updates["runtime_id"]
    if "model_preference" in updates:
        task.model_preference = updates["model_preference"]
    if "priority" in updates:
        task.priority = updates["priority"]
    if "task_type" in updates:
        task.task_type = updates["task_type"]
    if "tags" in updates:
        task.tags = updates["tags"]
    if "due_date" in updates:
        task.due_date = updates["due_date"]
    if "requires_approval" in updates:
        task.requires_approval = updates["requires_approval"]
    if "story_points" in updates:
        task.story_points = updates["story_points"]
    if "sprint_id" in updates:
        task.sprint_id = updates["sprint_id"]
    if "agent_id" in updates:
        workflow.assign_agent(task, updates["agent_id"], actor=actor)

    if body.status is not None:
        try:
            workflow.transition(
                task,
                body.status,
                actor=actor,
                blocked_reason=task.blocked_reason or "Manually blocked" if body.status is TaskStatus.BLOCKED else None,
                review_reason=task.review_reason or "Awaiting review" if body.status is TaskStatus.IN_REVIEW else None,
                pending_agent_run=True if body.status is TaskStatus.IN_PROGRESS else None,
            )
        except TaskRuleError as exc:
            raise HTTPException(status_code=400, detail=exc.user_message) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid task request") from exc

    await store.update(task)
    if body.status is TaskStatus.WONT_DO:
        # A run in progress holds its own copy of the task and would save it over this decision.
        await stop_task(store, task, actor=actor)
    _invalidate_task_caches(user_id=_user_id(user))
    return {"task": task.as_dict()}



_PURGEABLE_STATUSES = frozenset({"done", "failed", "cancelled", "wont_do"})


@task_router.post("/purge", summary="Bulk-delete terminal tasks older than N days")
async def purge_old_tasks(
    request: Request,
    days: int = Query(default=7, ge=1, le=365, description="Delete tasks completed/failed more than N days ago"),
    statuses: str = Query(default="done,failed,cancelled", description="Comma-separated statuses to purge"),
    user: Any = Depends(_current_user),
) -> dict:
    """Delete terminal (done/failed/cancelled) tasks older than ``days`` days.

    Keeps the last 24 h of any status untouched so in-flight work is safe.
    Returns the count of deleted tasks.
    """
    import time as _time
    store = _get_store(request)
    cutoff = _time.time() - days * 86400
    # Only terminal statuses are purgeable, and non-admins purge only their own
    # tasks — otherwise any user could wipe every tenant's live work.
    target_statuses = {s.strip().lower() for s in statuses.split(",")} & _PURGEABLE_STATUSES
    if _is_admin(user):
        owner_id = None
        all_tasks = await store.list_all(limit=_BULK_RETRY_LIMIT)
    else:
        owner_id = _user_id(user)
        all_tasks = await store.list_for_user(owner_id, limit=_BULK_RETRY_LIMIT)
    deleted = 0
    for task in all_tasks:
        ts = task.updated_at or task.created_at or 0
        if (
            task.status.lower() in target_statuses
            and isinstance(ts, (int, float))
            and ts < cutoff
        ):
            await store.delete(task.task_id, owner_id=owner_id)
            deleted += 1
    if deleted:
        _invalidate_task_caches()

    log.info("Purged %d terminal tasks older than %d days", deleted, days)
    return {"deleted": deleted, "days": days, "statuses": list(target_statuses)}

@task_router.delete("/{task_id}", status_code=204)
async def delete_task(task_id: str, request: Request, user: Any = Depends(_current_user)) -> None:
    owner_id = None if _is_admin(user) else _user_id(user)
    deleted = await _get_store(request).delete(task_id, owner_id=owner_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Task not found")
    _invalidate_task_caches(user_id=_user_id(user))


@task_router.post("/{task_id}/comments", status_code=201)
async def add_comment(
    task_id: str,
    body: CommentAddRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    user: Any = Depends(_current_user),
) -> dict[str, Any]:
    """Add a human comment — and act on it.

    A comment on a task is an instruction: the agent should read it and do what
    it says (including a requested status change), from ANY status. So a top-level
    comment (not a threaded reply) re-opens the task and re-queues it — the body
    is carried into the agent's conversation context and it runs again. A reply to
    an existing comment is treated as discussion and does NOT re-trigger a run, so
    threaded back-and-forth doesn't spam executions. This endpoint is human-only
    (session auth), so the agent's own log/comments never loop back through here.
    """
    task, store, actor = await _load_task(request, task_id, user)
    workflow = _get_workflow(request)
    reengage = not body.reply_to  # a threaded reply is discussion, not a new instruction
    try:
        if reengage:
            # follow_up appends the comment AND re-opens/re-queues from any state.
            workflow.follow_up(task, actor=actor, message=body.body)
            comment = task.comments[-1] if task.comments else None
        else:
            comment = workflow.add_comment(task, author=actor, body=body.body, reply_to=body.reply_to)
    except TaskRuleError as exc:
        raise HTTPException(status_code=400, detail=exc.user_message) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid task request") from exc
    await store.update(task)
    _invalidate_task_caches(user_id=_user_id(user))
    if reengage:
        _queue_task_execution(background_tasks, request, task.task_id)
    return {
        "comment": comment.model_dump() if comment else None,
        "task": task.as_dict(),
        "queued": reengage,
    }


@task_router.post("/{task_id}/approve")
async def approve_checkpoint(task_id: str, body: ApprovalRequest, request: Request, user: Any = Depends(_current_user)) -> dict[str, Any]:
    task, store, actor = await _load_task(request, task_id, user)
    workflow = _get_workflow(request)
    try:
        workflow.record_approval(
            task,
            checkpoint_id=body.checkpoint_id,
            approved=body.approve,
            actor=actor,
            reason=body.reason,
        )
    except TaskRuleError as exc:
        raise HTTPException(status_code=400, detail=exc.user_message) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid task request") from exc
    await store.update(task)
    _invalidate_task_caches(user_id=_user_id(user))
    return {"task": task.as_dict()}


@task_router.get("/{task_id}/screenshots/{shot_id}")
async def get_verification_screenshot(
    task_id: str, shot_id: str, request: Request, user: Any = Depends(_current_user),
) -> Response:
    """Serve a screenshot cited as evidence by the task's verification report.

    Only ids the report itself cites are served, so access follows the task's.
    """
    from tasks.screenshots import cited_shot_ids, get_screenshot

    task, _store, _actor = await _load_task(request, task_id, user)
    if shot_id not in cited_shot_ids(task):
        raise HTTPException(status_code=404, detail="Screenshot not found")
    try:
        shot = await get_screenshot(shot_id)
    except Exception as exc:
        log.exception("Screenshot read failed")
        raise HTTPException(status_code=503, detail="Screenshot unavailable") from exc
    if not shot:
        raise HTTPException(status_code=404, detail="Screenshot not found")
    media = shot.get("media_type") if shot.get("media_type") in {"image/jpeg", "image/png"} else "image/jpeg"
    return Response(content=bytes(shot["image"]), media_type=media, headers={"Cache-Control": "private, no-store"})


def _own_evidence_only(task: Task, fields: dict[str, Any]) -> dict[str, Any]:
    """Drop screenshot citations of other tasks' screenshots: the screenshot
    endpoint trusts a report's citations for access."""
    from tasks.screenshots import EVIDENCE_RE, cited_shot_ids

    own = cited_shot_ids(task)
    fields["evidence"] = [
        e for e in fields.get("evidence") or []
        if not (m := EVIDENCE_RE.match(str(e).strip())) or m.group(1) in own
    ]
    return fields


@task_router.post("/{task_id}/verification")
async def record_verification(
    task_id: str,
    body: VerificationRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    user: Any = Depends(_current_user),
) -> dict[str, Any]:
    """Record an independent verdict on a task (rule 49).

    The signed-in caller is the verifier. A passing verdict on a task waiting in
    review completes it; FAIL on a task in review or done re-opens it for rework.
    """
    task, store, actor = await _load_task(request, task_id, user)
    workflow = _get_workflow(request)
    verifiable = (TaskStatus.IN_REVIEW, TaskStatus.NEEDS_CLARIFICATION, TaskStatus.DONE)
    if task.status not in verifiable:
        # A verdict on unfinished work would later complete it unchecked.
        raise HTTPException(status_code=409, detail="Nothing to verify yet: the task has not finished")
    task.verification = TaskVerification(verifier=actor, **_own_evidence_only(task, body.model_dump()))
    task.add_log(
        f"Independent verification {body.verdict} recorded by {actor}",
        event_type="verification_recorded",
        actor=actor,
        task_status=task.status,
        metadata={"defects_found": len(body.defects_found), "fixed": len(body.fixed)},
    )
    reopened = False
    try:
        if body.verdict != "FAIL" and task.status in (TaskStatus.IN_REVIEW, TaskStatus.NEEDS_CLARIFICATION):
            workflow.transition(task, TaskStatus.DONE, actor=actor, message=f"Verified ({body.verdict}) by {actor}")
        elif body.verdict == "FAIL" and task.status in (TaskStatus.IN_REVIEW, TaskStatus.DONE):
            # The agents read task comments on the next run: tell them what to fix.
            problems = "\n".join(f"- {d}" for d in body.defects_found) or f"- {body.notes or 'No detail given'}"
            workflow.add_comment(task, author=actor, body=f"Verification failed. Fix these, then it will be checked again:\n{problems}")
            workflow.transition(
                task, TaskStatus.IN_PROGRESS, actor=actor, pending_agent_run=True,
                message=f"Verification FAILED by {actor}; sent back for rework",
            )
            reopened = True
    except TaskRuleError as exc:
        raise HTTPException(status_code=400, detail=exc.user_message) from exc
    await store.update(task)
    _invalidate_task_caches(user_id=_user_id(user))
    if reopened:
        _queue_task_execution(background_tasks, request, task_id)
    return {"task": task.as_dict(), "requeued": reopened}


@task_router.post("/{task_id}/approve-execution")
async def approve_execution(
    task_id: str,
    body: ExecutionApprovalRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    user: Any = Depends(_current_user),
) -> dict[str, Any]:
    """Decide a task's **pre-execution** approval gate (Autonomy Charter Gate Matrix).

    ``requires_approval`` tasks are parked by the dispatcher before they run.
    Approving here re-queues the task for execution; rejecting moves it to the
    terminal ``wont_do`` status (a human declined the work — reopenable via Retry,
    and not swept by the auto-retry/blocked-backlog machinery the way FAILED/BLOCKED are).
    """
    task, store, actor = await _load_task(request, task_id, user)
    workflow = _get_workflow(request)
    try:
        if body.approve and (body.guidance or "").strip():
            workflow.add_comment(task, author=actor, body=body.guidance.strip())
        workflow.approve_execution(task, actor=actor, approved=body.approve, reason=body.reason)
    except TaskRuleError as exc:
        raise HTTPException(status_code=400, detail=exc.user_message) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid task request") from exc
    await store.update(task)
    _invalidate_task_caches(user_id=_user_id(user))
    if body.approve:
        _queue_task_execution(background_tasks, request, task_id)
    return {"task": task.as_dict()}


@task_router.post("/{task_id}/retry")
async def retry_task(task_id: str, request: Request, user: Any = Depends(_current_user)) -> dict[str, Any]:
    task, store, actor = await _load_task(request, task_id, user)
    workflow = _get_workflow(request)
    try:
        workflow.retry(task, actor=actor)
    except TaskRuleError as exc:
        raise HTTPException(status_code=400, detail=exc.user_message) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid task request") from exc
    await store.update(task)
    _invalidate_task_caches(user_id=_user_id(user))
    return {"task": task.as_dict()}


_BULK_RETRY_LIMIT = 10_000


async def _bulk_retry(request: Request, user: Any, status: TaskStatus) -> dict[str, Any]:
    """Re-queue every task in *status* the caller may see; one bad task never aborts the batch."""
    store = _get_store(request)
    if _is_admin(user):
        found = await store.list_all(status=status, limit=_BULK_RETRY_LIMIT, include_log=True)
    else:
        found = await store.list_for_user(_user_id(user), status=status, limit=_BULK_RETRY_LIMIT)
    workflow = _get_workflow(request)
    actor = _user_id(user) or "user"
    retried = 0
    for task in found:
        try:
            workflow.retry(task, actor=actor)
            await store.update(task)
            retried += 1
        except Exception:  # nosec B110 — one bad task must not abort the batch
            continue
    if retried:
        _invalidate_task_caches(user_id=_user_id(user))
    result: dict[str, Any] = {"retried": retried, "scanned": len(found)}
    if len(found) >= _BULK_RETRY_LIMIT:
        result["truncated"] = True  # more may remain; calling again continues
    return result


@task_router.post("/retry-blocked", summary="Re-queue every BLOCKED task at once")
async def retry_blocked_tasks(request: Request, user: Any = Depends(_current_user)) -> dict[str, Any]:
    """Bulk-retry: move every BLOCKED task back into the queue in one call.

    A blocked task is one that exhausted its dispatch-retry budget (usually a
    transient provider/brain outage). After the cause is fixed, clearing the
    blocked column one card at a time is tedious — this re-arms them all. Scoped
    to the caller's own tasks; an admin also re-queues the shared autonomous
    (``system``) queue. Never touches ``wont_do`` (a human decision) or terminal
    ``failed`` tasks — those have ``/retry-failed``.
    """
    return await _bulk_retry(request, user, TaskStatus.BLOCKED)


@task_router.post("/retry-failed", summary="Re-queue every FAILED task at once")
async def retry_failed_tasks(request: Request, user: Any = Depends(_current_user)) -> dict[str, Any]:
    """Bulk-retry: move every FAILED task back to TODO (same scope rules as ``/retry-blocked``).

    A human retry resets each task's retry budget. The dispatcher still runs
    them one slot at a time, so this does not start them all at once.
    """
    return await _bulk_retry(request, user, TaskStatus.FAILED)


@task_router.post("/{task_id}/follow-up")
async def follow_up_task(
    task_id: str,
    body: FollowUpRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    user: Any = Depends(_current_user),
) -> dict[str, Any]:
    """Give a task new guidance and re-run it, carrying the conversation forward.

    This is the missing 'rerun / give follow-up command' capability: the message is
    appended to the task thread and the task is re-opened and re-queued (the
    dispatcher picks it up; we also kick an immediate background run).
    """
    task, store, actor = await _load_task(request, task_id, user)
    workflow = _get_workflow(request)
    try:
        workflow.follow_up(
            task,
            actor=actor,
            message=body.message,
            model_preference=body.model_preference,
        )
    except TaskRuleError as exc:
        raise HTTPException(status_code=400, detail=exc.user_message) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid task request") from exc
    await store.update(task)
    _invalidate_task_caches(user_id=_user_id(user))
    _queue_task_execution(background_tasks, request, task.task_id)
    return {"task": task.as_dict(), "queued": True}


@task_router.post("/{task_id}/escalate")
async def escalate_task(task_id: str, request: Request, user: Any = Depends(_current_user)) -> dict[str, Any]:
    task, store, actor = await _load_task(request, task_id, user)
    workflow = _get_workflow(request)
    try:
        workflow.escalate(task, actor=actor)
    except TaskRuleError as exc:
        raise HTTPException(status_code=400, detail=exc.user_message) from exc
    await store.update(task)
    _invalidate_task_caches(user_id=_user_id(user))
    return {"task": task.as_dict()}


@task_router.patch("/{task_id}/clarify")
async def clarify_task(task_id: str, body: ClarifyRequest, request: Request, user: Any = Depends(_current_user)) -> dict[str, Any]:
    task, store, actor = await _load_task(request, task_id, user)
    task.status = TaskStatus.NEEDS_CLARIFICATION
    task.blocked_reason = body.reason
    task.add_log(
        f"Clarification requested: {body.reason}",
        event_type="clarification_requested",
        actor=actor,
        task_status=task.status,
    )
    task.touch()
    await store.update(task)
    _invalidate_task_caches(user_id=_user_id(user))
    return {"task": task.as_dict()}


@task_router.post("/{task_id}/run", status_code=202)
async def run_task(
    task_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    user: Any = Depends(_current_user),
) -> dict[str, Any]:
    task, store, actor = await _load_task(request, task_id, user)

    if task.status in {TaskStatus.BLOCKED, TaskStatus.IN_REVIEW, TaskStatus.DONE}:
        raise HTTPException(
            status_code=400,
            detail=f"Task in status '{task.status.value}' cannot be run directly. Move it back to todo/in_progress or use retry.",
        )

    arm_run(task)
    if task.status is TaskStatus.TODO:
        task.add_log(
            "Task queued for immediate execution",
            event_type="execution_requested",
            actor=actor,
            task_status=task.status,
        )
    await store.update(task)
    _invalidate_task_caches(user_id=_user_id(user))
    _queue_task_execution(background_tasks, request, task.task_id)
    return {"task": task.as_dict(), "queued": True}
