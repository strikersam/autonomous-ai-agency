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
import logging
import threading
import uuid
from collections import deque
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from packages.storage import state_persistence as _persist

log = logging.getLogger("qwen-proxy")

COLLECTION = "local_metrics"
_RETENTION = timedelta(days=90)  # rows written before this module have no expiry and stay
_MAX_BUFFERED = 5000
_BATCH = 200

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
    token = _identity.set({k: str(v) for k, v in fields.items() if v})
    try:
        yield
    finally:
        _identity.reset(token)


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
    return {
        "timestamp": now, "email": "agency", "department": "agent",
        "task_name": "agent-task" if agent else "model call", "agent": agent,
        "model": model, "provider": provider_id, "tag": tag or "untagged",
        "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
        "latency_ms": int(latency_ms or 0), "cost_usd": round(saved, 6),
        "spend_usd": round(spend_usd, 6), "trace_id": str(uuid.uuid4()),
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
        if not _persist.persistence_enabled():
            return
        _buffer.append(build_row(model, prompt_tokens, completion_tokens,
                                 **{**fields, **(_identity.get() or {})}))
        _persist.fire_and_forget(flush())
    except Exception as exc:  # noqa: BLE001 - accounting must never break a model call
        log.debug("usage ledger: call not recorded: %s", exc)


async def flush() -> None:
    """Write buffered rows. A failed batch goes back in the buffer. Never raises."""
    while _buffer:
        batch: list[dict[str, Any]] = []
        while _buffer and len(batch) < _BATCH:
            try:
                batch.append(_buffer.popleft())
            except IndexError:  # another thread took the last row
                break
        done = 0
        try:
            col = _persist.collection(COLLECTION)
            if col is None:
                raise RuntimeError("no database")
            await _persist.ensure_ttl_index(COLLECTION, col, "expires_at")
            await _persist.ensure_index(COLLECTION, col, "timestamp")
            for row in batch:
                await col.insert_one(dict(row))
                done += 1
        except Exception as exc:  # noqa: BLE001 - keep the rows for the next flush
            room = _MAX_BUFFERED - len(_buffer)
            _buffer.extendleft(reversed(batch[done:][-room:] if room else []))
            _persist.warn_limited("usage-ledger", "usage ledger write failed (will retry): %s", exc)
            return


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


def group_pipeline(since: datetime) -> list[dict[str, Any]]:
    """MongoDB pipeline whose output ``summarise`` accepts: one document per tag."""
    fields = ("prompt_tokens", "completion_tokens", "cost_usd", "spend_usd")
    return [
        {"$match": {"timestamp": {"$gte": since}}},
        {"$group": {"_id": "$tag", "calls": {"$sum": 1}, "tag": {"$first": "$tag"},
                    **{f: {"$sum": f"${f}"} for f in fields}}},
    ]
