"""packages/ai/brain_saved_roles.py — the operator's saved role models, read without awaiting.

The agent loop resolves each role's model synchronously
(``brain_config.resolve_role_model_sync``). It used to honour the saved
BrainConfig only while the in-process cache was under five seconds old; past
that it fell through to ``AGENT_<ROLE>_MODEL`` or the safe default. Nothing
refreshes the cache between agent calls, so a model the operator picked in the
Brain settings was mostly ignored and calls went to whatever the deploy's env
named.

A saved choice a few seconds old is still the operator's choice, and much
closer to it than an env default. So the cached value is used at any age, and a
stale cache schedules one background refresh so a change made elsewhere (another
worker, a PATCH) still lands within a call or two.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

log = logging.getLogger("qwen-proxy")

# Strong references: the event loop keeps only weak ones to running tasks.
_refreshes: set[asyncio.Task[Any]] = set()


def _refresh_soon(store: Any) -> None:
    """Start one background reload of *store* when called inside a running loop."""
    if _refreshes:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop (a sync caller); the next async read refreshes it
    task = loop.create_task(store.get_brain_config())
    _refreshes.add(task)
    task.add_done_callback(_refreshes.discard)


def saved_role_model(store: Any, field: str, ttl_s: float, provider: str | None = None) -> str | None:
    """The saved model for BrainConfig *field*, or None when there is none to use.

    *provider*, when given, must be the saved ``primary_provider``: the saved
    models belong to that provider. Never raises.
    """
    try:
        cfg = getattr(store, "_cache", None) if store is not None else None
        if cfg is None:
            return None
        if time.monotonic() - float(getattr(store, "_cache_at", 0.0)) >= ttl_s:
            _refresh_soon(store)
        if provider is not None and provider != str(getattr(cfg, "primary_provider", "")).strip():
            return None
        val = getattr(cfg, field, None)
        return val.strip() if isinstance(val, str) and val.strip() else None
    except Exception:  # noqa: BLE001 - resolution is hot-path and must not throw
        log.debug("brain_saved_roles: saved %s unreadable", field, exc_info=True)
        return None
