"""``GET /api/home/summary``: what the agency got done, for the Home screen."""
from __future__ import annotations

import asyncio
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from services import home_summary
from tasks.api import _current_user, _is_admin, _user_id
from tasks.store import get_task_store

router = APIRouter(prefix="/api/home", tags=["home"])

_KEEP_S, _MAX_KEPT = 20.0, 200
_kept: dict[str, tuple[float, dict[str, Any]]] = {}
_lock = asyncio.Lock()


class Day(BaseModel):
    date: str
    finished: int


class Result(BaseModel):
    task_id: str
    title: str
    finished_at: float
    outcome: str = ""
    pr_url: str | None = None


class Repair(BaseModel):
    task_id: str
    title: str
    state: Literal["fixed", "fixing", "stuck"]


class SelfRepair(BaseModel):
    window_days: int
    fixed: int
    fixing: int
    stuck: int
    recent: list[Repair]


class HomeSummary(BaseModel):
    days: list[Day]
    finished_this_week: int
    finished_week_before: int
    capped: bool = False  # more tasks than are read: the numbers are a minimum
    results: list[Result]
    self_repair: SelfRepair


@router.get("/summary", response_model=HomeSummary)
async def get_home_summary(user: Any = Depends(_current_user)) -> dict[str, Any]:
    """Over the same tasks as the board: an admin sees all, others their own and the agency's."""
    owner = None if _is_admin(user) else _user_id(user)
    key = "admin" if owner is None else f"user:{owner}"
    async with _lock:  # Home polls: several open tabs share one read
        kept = _kept.get(key)
        if kept is None or time.monotonic() - kept[0] > _KEEP_S:
            if len(_kept) >= _MAX_KEPT:
                _kept.clear()
            kept = _kept[key] = (time.monotonic(), await home_summary.summary(get_task_store(), owner))
        return kept[1]
