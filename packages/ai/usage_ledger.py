"""packages/ai/usage_ledger.py — one stored row per completed model call.

The dashboard's token and cost figures read the ``local_metrics`` collection.
Only hosted chat used to write it, and only with Langfuse configured, so agent
work showed as zero. ``cost_tracker.record_usage`` now feeds this ledger, which
every routed call already passes through.

``record`` never blocks or raises. Rows are buffered in memory and written by
``flush``: at once when the call ran on the server loop, otherwise (a worker
thread, or a short-lived loop) by the next flush, which the dashboard endpoints
also trigger before they read. Rows hold counts and names, never prompts.
"""
from __future__ import annotations

import contextvars
import functools
import logging
import sys
import threading
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from packages.storage import state_persistence as _persist

log = logging.getLogger("qwen-proxy")

COLLECTION = "local_metrics"
_RETENTION = timedelta(days=90)  # rows written before this module have no expiry and stay
_MAX_BUFFERED = 5000
_PAGE = 5000
_DUPLICATE_KEY = 11000  # MongoDB: this row is already stored

_buffer: deque[dict[str, Any]] = deque(maxlen=_MAX_BUFFERED)
_identity: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "usage_identity", default=None
)


@dataclass
class Tally:
    """Tokens and estimated spend of the calls made inside one ``tally()`` block."""

    calls: int = 0
    tokens: int = 0
    cost_usd: float = 0.0


_tally: contextvars.ContextVar[Tally | None] = contextvars.ContextVar("usage_tally", default=None)
_tally_lock = threading.Lock()


@contextmanager
def tally() -> Iterator[Tally]:
    """Add up every model call made inside the block, child tasks included."""
    spent = Tally()
    token = _tally.set(spent)
    try:
        yield spent
    finally:
        _tally.reset(token)


@contextmanager
def identity(**fields: Any) -> Iterator[None]:
    """Name who and what the calls inside the block are for (email, department, task_name)."""
    token = _identity.set({**(_identity.get() or {}), **{k: str(v) for k, v in fields.items() if v}})
    try:
        yield
    finally:
        _identity.reset(token)


def for_owner(call: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Attribute the model calls of an agent method to the user its runner works for."""
    @functools.wraps(call)
    async def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        with identity(email=self.email, department=self.department, task_name="agent-task"):
            return await call(self, *args, **kwargs)
    return wrapped


def build_row(
    model: str, prompt_tokens: int, completion_tokens: int, *, provider_id: str = "",
    latency_ms: int = 0, spend_usd: float = 0.0, tag: str = "untagged", **who: Any,
) -> dict[str, Any]:
    """One ledger row. ``cost_usd`` is the commercial price avoided; ``spend_usd`` the estimate paid."""
    from commercial_equivalent import estimate_commercial_equivalent_usd
    from packages.ai.agent_budget import current_agent

    now = datetime.now(timezone.utc)
    saved, _ = estimate_commercial_equivalent_usd(model, prompt_tokens, completion_tokens)
    agent = current_agent()
    row_id = str(uuid.uuid4())
    return {
        "timestamp": now, "email": "agency", "department": "agent",
        "task_name": "agent-task" if agent else "model call", "agent": agent,
        "model": model, "provider": provider_id, "tag": tag or "untagged",
        "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
        "latency_ms": int(latency_ms or 0), "cost_usd": round(saved, 6),
        "spend_usd": round(spend_usd, 6), "_id": row_id, "trace_id": row_id,
        **{k: v for k, v in who.items() if v}, **_persist.expiry_fields(now + _RETENTION),
    }


def record(model: str, prompt_tokens: int, completion_tokens: int, **fields: Any) -> None:
    """Count one completed call and queue its row. Never raises."""
    try:
        spent = _tally.get()
        if spent is not None:
            with _tally_lock:
                spent.calls += 1
                spent.tokens += prompt_tokens + completion_tokens
                spent.cost_usd += float(fields.get("spend_usd") or 0.0)
        store(build_row(model, prompt_tokens, completion_tokens,
                        **{**fields, **(_identity.get() or {})}))
        schedule_flush()
    except Exception as exc:  # noqa: BLE001 - accounting must never break a model call
        log.debug("usage ledger: call not recorded: %s", exc)


def store(row: dict[str, Any]) -> None:
    """Queue one row for the next flush. Safe from any thread."""
    if _persist.persistence_enabled():
        _buffer.append(row)


def schedule_flush() -> None:
    """Write queued rows soon, when called on the server loop."""
    if _buffer:
        _persist.fire_and_forget(flush())


def _collection() -> Any | None:
    if "backend.server" in sys.modules:
        return _persist.collection(COLLECTION)
    # The standalone proxy: same configured store, without importing the backend.
    from db import get_store

    return getattr(get_store(), COLLECTION)


async def flush() -> None:
    """Write queued rows; what cannot be written stays queued. Never raises."""
    if not _buffer or not _persist.persistence_enabled():
        return
    try:
        col = _collection()
        if col is None:
            raise RuntimeError("no database")
        await _persist.ensure_ttl_index(COLLECTION, col, "expires_at")
        await _persist.ensure_index(COLLECTION, col, "timestamp")
    except Exception as exc:  # noqa: BLE001 - keep the rows for the next flush
        _persist.warn_limited("usage-ledger", "usage ledger unavailable (will retry): %s", exc)
        return
    for _ in range(len(_buffer)):
        try:
            row = _buffer.popleft()
        except IndexError:  # another flush took the last row
            return
        try:
            # The row's own id makes a repeated write harmless.
            await col.insert_one(dict(row))
        except BaseException as exc:
            if getattr(exc, "code", None) == _DUPLICATE_KEY:
                continue
            _buffer.append(row)  # at the back, so one bad row cannot block the rest
            if not isinstance(exc, Exception):
                raise  # cancelled
            _persist.warn_limited("usage-ledger", "usage ledger write failed (will retry): %s", exc)
            return


async def sqlite_rows(col: Any, since: datetime, email: str | None = None) -> list[dict[str, Any]]:
    """SQLite rows from *since* on, newest first.

    Pages through the ``created_at`` index: a row is stored at or after its call, so
    the first page that ends before *since* is the last one needed.
    """
    cutoff, rows, offset = since.isoformat(), [], 0
    query = {"email": email} if email else {}
    while True:
        page = await col.find(query).sort("created_at", -1).skip(offset).limit(_PAGE).to_list(length=_PAGE)
        rows += [r for r in page if str(r.get("timestamp") or "").replace(" ", "T", 1) >= cutoff]
        if len(page) < _PAGE or str(page[-1].get("created_at") or "") < cutoff:
            return sorted(rows, key=lambda r: str(r["timestamp"]), reverse=True)
        offset += _PAGE


def summarise(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Totals plus a per-tag split. A row is one call, or a pre-grouped count (``calls``)."""
    total = {"total_requests": 0, "total_tokens": 0, "total_savings_usd": 0.0, "total_spend_usd": 0.0}
    by_tag: dict[str, dict[str, Any]] = {}
    for row in rows:
        calls = int(row.get("calls", 1))
        tokens = int(row.get("prompt_tokens") or 0) + int(row.get("completion_tokens") or 0)
        spend = float(row.get("spend_usd") or 0.0)
        total["total_requests"] += calls
        total["total_tokens"] += tokens
        total["total_savings_usd"] += float(row.get("cost_usd") or 0.0)
        total["total_spend_usd"] += spend
        entry = by_tag.setdefault(str(row.get("tag") or "untagged"),
                                  {"calls": 0, "total_tokens": 0, "estimated_cost_usd": 0.0})
        entry["calls"] += calls
        entry["total_tokens"] += tokens
        entry["estimated_cost_usd"] = round(entry["estimated_cost_usd"] + spend, 6)
    for key in ("total_savings_usd", "total_spend_usd"):
        total[key] = round(total[key], 6)
    return {**total, "by_tag": by_tag}


def group_pipeline(since: datetime, email: str | None = None) -> list[dict[str, Any]]:
    """MongoDB pipeline whose output ``summarise`` accepts: one document per tag."""
    match = {"timestamp": {"$gte": since}, **({"email": email} if email else {})}
    fields = ("prompt_tokens", "completion_tokens", "cost_usd", "spend_usd")
    return [
        {"$match": match},
        {"$group": {"_id": "$tag", "calls": {"$sum": 1}, "tag": {"$first": "$tag"},
                    **{f: {"$sum": f"${f}"} for f in fields}}},
    ]
