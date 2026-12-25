"""Keep a run's sandbox alive while the model is thinking.

A sandbox ends by itself some minutes after its last sign of life, so a crashed server leaves none
behind. Only tool calls gave that sign. With a slow local model, or several tasks waiting for it, the
next tool call came later than that: the sandbox was gone and the run's work with it.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import weakref
from typing import Any

log = logging.getLogger("qwen-proxy")

_EVERY_S = 120.0
# Without any tool call for this long nobody is working in it any more: let it expire as before.
_MAX_IDLE_S = 1800.0


def start(session: Any) -> asyncio.Task[None]:
    """Refresh the lifetime of *session*'s sandbox until it is closed, dropped or long unused."""
    every = min(_EVERY_S, session._config.timeout_sec / 3)
    return asyncio.create_task(_beat(weakref.ref(session), every, time.monotonic()), name="sandbox-heartbeat")


def stop(beat: asyncio.Task[None] | None) -> None:
    """End the refreshes. Never raises: the sandbox must be closed even when its event loop is gone."""
    if beat is not None:
        with contextlib.suppress(RuntimeError):
            beat.cancel()


async def _beat(ref: weakref.ref[Any], every: float, opened: float) -> None:
    while True:
        await asyncio.sleep(every)
        if not await _refresh(ref(), opened):
            return


async def _refresh(session: Any, opened: float) -> bool:
    """One sign of life; False when there is no open sandbox left to keep.

    The caller holds the session only weakly: one that nobody else holds must not live on because of this.
    """
    sandbox = getattr(session, "_sandbox", None)
    if sandbox is None:
        return False
    if time.monotonic() - max(opened, session._last_keepalive) <= _MAX_IDLE_S:
        try:
            await sandbox.set_timeout(session._config.timeout_sec)
        except Exception as exc:  # noqa: BLE001 - the next tool call reports a sandbox that is gone
            log.debug("Sandbox heartbeat failed (best-effort): %s", exc)
    return True  # also when long unused: a later tool call counts as use again
