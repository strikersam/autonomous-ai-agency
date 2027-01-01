"""services/home_summary.py — what the agency got done, for the Home screen.

Home showed the self-healing engine's counters, which live in memory and were zero after every
restart, and sign-ins as "recent activity" (operator, 2027-01-01). Both are answered from the
stored tasks instead: what was finished, and what became of the problems the agency found
itself. Only small fields are read, so the board's size does not matter.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from tasks.independent_verifier import PR_RE
from tasks.models import TaskStatus
from tasks.store import _AGENCY_OWNER_ID, TaskStore, _ts_to_float

_DAY_S = 86400.0
_DAYS = 14
_REPAIR_DAYS = 30
_RESULTS = 5
_MAX_ROWS = 10_000
_RESULT_CHARS, _LINE_CHARS = 20_000, 500
# Tasks the agency files about its own errors (agent/improvement_loop.py).
_SELF_FOUND = "auto-improvement"
_FIELDS = ("task_id", "title", "status", "completed_at", "updated_at")
_STATE = {TaskStatus.DONE.value: "fixed", TaskStatus.FAILED.value: "stuck", TaskStatus.BLOCKED.value: "stuck",
          TaskStatus.NEEDS_CLARIFICATION.value: "stuck", TaskStatus.TODO.value: "fixing",
          TaskStatus.IN_PROGRESS.value: "fixing", TaskStatus.IN_REVIEW.value: "fixing"}


async def _rows(store: TaskStore, query: dict[str, Any], fields: tuple[str, ...], since: float = 0.0,
                ) -> list[dict[str, Any]]:
    """The *fields* of the tasks that match *query* and changed after *since*, newest first."""
    if store._mode == "mongo":
        if since:
            # Most dates are numbers, some older ones ISO text; each is compared with its own kind.
            text = datetime.fromtimestamp(since, timezone.utc).isoformat()
            query = {**query, "$or": [{"updated_at": {"$gte": since}}, {"updated_at": {"$gte": text}}]}
        cursor = store._collection.find(query, {"_id": 0, **{f: 1 for f in fields}})
        return await cursor.sort("updated_at", -1).limit(_MAX_ROWS).to_list(length=_MAX_ROWS)

    def matches(doc: dict[str, Any]) -> bool:
        for key, wanted in query.items():
            value = doc.get(key)
            if isinstance(wanted, dict):
                if value not in wanted["$in"]:
                    return False
            elif value != wanted and not (isinstance(value, list) and wanted in value):
                return False
        return _ts_to_float(doc.get("updated_at")) >= since

    found = sorted((d for d in store._mem.values() if matches(d)),
                   key=lambda d: _ts_to_float(d.get("updated_at")), reverse=True)
    return [{f: d.get(f) for f in fields} for d in found[:_MAX_ROWS]]


def _finished_at(row: dict[str, Any]) -> float:
    """0 when unknown; a later change of the task says nothing about when it was finished."""
    return _ts_to_float(row.get("completed_at"))


def _headline(result: Any) -> str:
    """The first real sentence of a task's result, without markup."""
    for line in str(result or "")[:_RESULT_CHARS].splitlines():
        line = line[:_LINE_CHARS]  # the link pattern gets slow on very long lines
        line = re.sub(r"[*_`#>|]+", "", re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", line)).strip(" -\t")
        if len(line) >= 20 and not line.startswith(("{", "[", "http", "diff ")):
            return line[:220]
    return ""


async def _results(store: TaskStore, finished: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The newest finished tasks with their outcome and pull request."""
    newest = finished[:_RESULTS]
    ids = [r["task_id"] for r in newest]
    more = {r["task_id"]: r for r in await _rows(
        store, {"task_id": {"$in": ids}}, ("task_id", "result", "verification"))} if ids else {}
    out = []
    for row in newest:
        extra = more.get(row["task_id"]) or {}
        proof = " ".join(str(e) for e in (extra.get("verification") or {}).get("evidence") or [])
        link = PR_RE.search(f"{proof} {str(extra.get('result') or '')[-_RESULT_CHARS:]}")
        out.append({"task_id": row["task_id"], "title": row["title"], "finished_at": _finished_at(row),
                    "outcome": _headline(extra.get("result")), "pr_url": link.group(0) if link else None})
    return out


async def summary(store: TaskStore, owner_id: str | None, *, now: float | None = None) -> dict[str, Any]:
    """Home's numbers over every task (*owner_id* None, for admins) or one user's and the agency's."""
    now = now or time.time()
    scope: dict[str, Any] = {} if owner_id is None else {"owner_id": {"$in": [owner_id, _AGENCY_OWNER_ID]}}
    done = await _rows(store, {**scope, "status": TaskStatus.DONE.value}, _FIELDS, now - _DAYS * _DAY_S)
    capped = len(done) >= _MAX_ROWS
    done = sorted((r for r in done if _finished_at(r) > now - _DAYS * _DAY_S), key=_finished_at, reverse=True)
    today = datetime.fromtimestamp(now, timezone.utc).date()
    per_day = {(today - timedelta(days=n)).isoformat(): 0 for n in reversed(range(_DAYS))}
    for row in done:
        day = datetime.fromtimestamp(_finished_at(row), timezone.utc).date().isoformat()
        if day in per_day:
            per_day[day] += 1
    counts = list(per_day.values())

    own = [{"task_id": r["task_id"], "title": r["title"], "state": _STATE[r["status"]]}
           for r in await _rows(store, {**scope, "tags": _SELF_FOUND}, _FIELDS, now - _REPAIR_DAYS * _DAY_S)
           if r.get("status") in _STATE]
    return {
        "days": [{"date": day, "finished": n} for day, n in per_day.items()],
        "finished_this_week": sum(counts[-7:]), "finished_week_before": sum(counts[:-7]),
        "capped": capped,
        "results": await _results(store, done),
        "self_repair": {"window_days": _REPAIR_DAYS, "recent": own[:4],
                        **{state: sum(r["state"] == state for r in own) for state in ("fixed", "fixing", "stuck")}},
    }
