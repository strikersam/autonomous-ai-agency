"""services/sandbox_leak_trace.py — name the code that leaked a sandbox session.

A sandbox SDK client (Daytona's is aiohttp) that is never closed surfaces later
only as asyncio's "Unclosed client session" when the garbage collector runs. That
message carries no traceback, so production could not say which run leaked it
(2026-12-13). Each opened session registers here with the call stack that opened
it; if the session is collected while still open, the log line names that stack.
"""
from __future__ import annotations

import logging
import traceback
import weakref
from typing import Any

log = logging.getLogger("qwen-proxy")

# Frames kept from the opening call stack: enough to reach the run or task that
# asked for the sandbox without flooding the log.
_STACK_FRAMES = 12


def _report_leak(provider: str, sandbox_id: str, opened_at: str) -> None:
    log.error(
        "Sandbox session leaked: provider=%s sandbox=%s was garbage-collected without "
        "close(). Opened at:\n%s",
        provider,
        sandbox_id or "?",
        opened_at,
    )


def track_open(session: Any, provider: str, sandbox_id: str) -> Any:
    """Arm a leak report for *session*; call :func:`mark_closed` on the result when it closes.

    Returns the finalizer. It runs once, only if *session* is collected while armed.
    """
    opened_at = "".join(traceback.format_stack(limit=_STACK_FRAMES)[:-1])
    finalizer = weakref.finalize(session, _report_leak, provider, sandbox_id, opened_at)
    # Sessions still open when the process exits are shutdown, not leaks.
    finalizer.atexit = False
    return finalizer


def mark_closed(finalizer: Any) -> None:
    """Disarm a finalizer from :func:`track_open`; safe to call with ``None`` or twice."""
    if finalizer is not None:
        finalizer.detach()
