"""REST endpoints for agile sprint management.

Uses the process-wide AgileManager singleton from services/skill_bindings.py
so sprint state accumulates across requests.

Sprints are kept in the shared database (agents/sprint_store.py). The agency plans its own
weekly sprint (agents/sprint_planner.py); the endpoints here are for the board and for people.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from agents import sprint_store

log = logging.getLogger("qwen-proxy")

agile_router = APIRouter(prefix="/api/agile", tags=["agile"])


def _get_mgr() -> Any:
    from services.skill_bindings import _get_agile_manager
    return _get_agile_manager()


async def _stored_sprint(sprint_id: str) -> Any:
    """The newest stored state of a sprint; 404 when there is none."""
    mgr = _get_mgr()
    await sprint_store.refresh(mgr)
    sprint = mgr.get_sprint(sprint_id)
    if sprint is None:
        raise HTTPException(status_code=404, detail="Sprint not found")
    return sprint


async def _require_auth(request: Request) -> Any:
    user = getattr(request.state, "user", None)
    if user is not None:
        return user
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth[:7].lower() == "bearer " else request.headers.get("x-api-key", "").strip()
    if token:
        try:
            from tokens import verify_token
            payload = verify_token(token, token_type="access")  # nosec B106
            if payload:
                return payload
        except Exception:  # nosec B110
            pass
    raise HTTPException(status_code=401, detail="Not authenticated")


def _sprint_to_dict(sprint: Any, *, titles: bool = True) -> dict[str, Any]:
    """A sprint for the board; without *titles* nothing that quotes a task."""
    from agents.sprint_planner import pace, summary

    metrics = sprint.get_metrics()
    return {
        "sprint_id": sprint.sprint_id,
        "name": sprint.name,
        "goal": sprint.goal if titles or not sprint.automatic else "",
        "status": sprint.status.value,
        "start_date": sprint.start_date.isoformat() if sprint.start_date else None,
        "end_date": sprint.end_date.isoformat() if sprint.end_date else None,
        "story_count": sprint.story_count,
        "scope_added": sprint.scope_added,
        "automatic": sprint.automatic,
        "review": summary(sprint) if titles else {},
        "standup": list(sprint.standup) if titles and sprint.status.value == "active" else [],
        "metrics": {
            "total_points": metrics.total_points,
            "completed_points": metrics.completed_points,
            "health": pace(sprint) or metrics.health.value,
            "days_remaining": round(metrics.days_remaining, 1),
            "completion_percentage": round(metrics.completion_percentage, 1),
            "burndown_rate": round(metrics.burndown_rate, 2),
        },
    }


def _is_admin(request: Request) -> bool:
    try:
        return bool(_require_admin(request))
    except HTTPException:
        return False


def _require_admin(request: Request) -> Any:
    """Sprints are one platform-wide board, so changing them needs the admin role."""
    from packages.auth.rbac import require_admin

    return require_admin(request)


# ── Request schemas ─────────────────────────────────────────────────────────

class SprintCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    goal: str = Field(default="", max_length=1000)


class SprintStartRequest(BaseModel):
    duration_days: int = Field(default=14, ge=1, le=90)


# ── Endpoints ───────────────────────────────────────────────────────────────

@agile_router.get("/sprints")
async def list_sprints(request: Request) -> dict[str, Any]:
    """All sprints. Task titles are for admins: a sprint holds the agency's tasks, not the caller's."""
    mgr, titles = _get_mgr(), _is_admin(request)
    async with sprint_store.lock:
        await sprint_store.refresh(mgr)
        return {"ok": True, "data": [_sprint_to_dict(s, titles=titles) for s in mgr._sprints.values()]}


@agile_router.post("/sprints", status_code=201)
async def create_sprint(body: SprintCreateRequest, _user: Any = Depends(_require_admin)) -> dict[str, Any]:
    async with sprint_store.lock:
        sprint = _get_mgr().create_sprint(name=body.name, goal=body.goal)
        await sprint_store.save(sprint)
    return {"ok": True, "data": _sprint_to_dict(sprint)}


@agile_router.post("/sprints/{sprint_id}/start")
async def start_sprint(sprint_id: str, body: SprintStartRequest = SprintStartRequest(), _user: Any = Depends(_require_admin)) -> dict[str, Any]:
    async with sprint_store.lock:
        sprint = await _stored_sprint(sprint_id)
        try:
            sprint.start(duration_days=body.duration_days)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=f"Cannot start a sprint that is {sprint.status.value}"
            ) from exc
        await sprint_store.save(sprint)
    return {"ok": True, "data": _sprint_to_dict(sprint)}


@agile_router.post("/sprints/{sprint_id}/complete")
async def complete_sprint(sprint_id: str, _user: Any = Depends(_require_admin)) -> dict[str, Any]:
    async with sprint_store.lock:
        sprint = await _stored_sprint(sprint_id)
        try:
            metrics = sprint.complete()
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=f"Cannot complete a sprint that is {sprint.status.value}"
            ) from exc
        await sprint_store.save(sprint)
    return {
        "ok": True,
        "data": {
            "sprint": _sprint_to_dict(sprint),
            "metrics": {
                "total_points": metrics.total_points,
                "completed_points": metrics.completed_points,
                "completion_percentage": round(metrics.completion_percentage, 1),
            },
        },
    }


@agile_router.get("/velocity")
async def get_velocity() -> dict[str, Any]:
    from agents.agile_sprints import SprintStatus
    mgr = _get_mgr()
    async with sprint_store.lock:
        await sprint_store.refresh(mgr)
    predicted = mgr.predicted_velocity()
    history = []
    for sprint in mgr._sprints.values():
        if sprint.status == SprintStatus.COMPLETED and sprint._historical_velocity:
            history.append({
                "sprint_id": sprint.sprint_id,
                "name": sprint.name,
                "velocity": sprint._historical_velocity[-1],
            })
    return {
        "ok": True,
        "data": {
            "predicted_velocity": round(predicted, 1),
            "sprint_count": mgr.sprint_count,
            "history": history,
        },
    }
