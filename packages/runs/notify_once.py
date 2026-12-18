"""packages/runs/notify_once.py — send a notification at most once per step, inside a run.

A recovered run replays the step it was in, so a message that step already sent would
be sent again. ``send_once`` records each send made while a composition step holds the
run lease in the operation ledger (``packages/runs/operations.py``) and skips a send the
ledger already shows as delivered. Outside a run it just calls ``send``: callers keep
their exact behaviour there.

``send`` reports one of three outcomes:

* ``"sent"``: the service accepted the message; the operation is committed.
* ``"not_sent"``: the service answered with an error before accepting it; the operation
  is failed, so a later attempt may send it.
* ``"unknown"``: a timeout or dropped connection after the request left. It may have been
  delivered, so the operation stays ``executing``: a later recovery reconciles it, and
  notification services cannot be queried, so the run parks for a person instead of
  sending again.

Two messages the step means to send (the same text twice on purpose) are told apart by
their occurrence: by default ``<step key>#<n>``, where ``n`` counts this step
execution's calls. A replay of the step makes the same calls in the same order, so it
reproduces the same occurrences and finds them delivered.
"""
from __future__ import annotations

import contextvars
import hashlib
import logging
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Literal

from packages.runs.operations import UNKNOWN, OperationLedger, register_reconciler
from packages.runs.store import RunStore, get_run_store

log = logging.getLogger("qwen-proxy")

SendOutcome = Literal["sent", "not_sent", "unknown"]
SEND_TIMEOUT_S = 30.0


@dataclass
class StepScope:
    """The step a composition is running in this context, and its send counter."""

    key: str
    sends: int = field(default=0)
    store: RunStore | None = None  # the composer's store (the ledger lives there)


_STEP: contextvars.ContextVar[StepScope | None] = contextvars.ContextVar(
    "notify_step", default=None)


def enter_step(key: str, store: RunStore | None = None) -> contextvars.Token:
    """Mark the current context as running step *key* (the composer calls this)."""
    return _STEP.set(StepScope(key=key, store=store))


def leave_step(token: contextvars.Token) -> None:
    """Undo ``enter_step``."""
    _STEP.reset(token)


def next_occurrence() -> str:
    """The next default occurrence for this step execution (``<step>#<n>``)."""
    scope = _STEP.get()
    if scope is None:
        scope = StepScope(key="run")
        _STEP.set(scope)
    occurrence = f"{scope.key}#{scope.sends}"
    scope.sends += 1
    return occurrence


def held_lease():
    """The composition lease this coroutine runs under, or ``None`` outside a run."""
    from packages.runs.worker import current_lease  # lazy: keeps senders' imports light

    return current_lease()


def tool_for(kind: str) -> str:
    """The ledger tool name of notifications of *kind* (``notify_telegram``)."""
    return f"notify_{kind}"


def _never_queryable(op) -> str:
    return UNKNOWN  # a sent notification cannot be looked up afterwards


def _ensure_reconciler(kind: str) -> None:
    register_reconciler(tool_for(kind), _never_queryable)


_ensure_reconciler("telegram")


def message_digest(kind: str, target: str, occurrence: str, text: str) -> str:
    """The identity of one intended message (the text itself is never stored)."""
    raw = f"{kind}|{target}|{occurrence}|{text}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


async def send_once(kind: str, target: str, text: str,
                    send: Callable[[], Awaitable[SendOutcome]], *,
                    occurrence: str | None = None,
                    store: RunStore | None = None) -> SendOutcome:
    """Call *send* unless this step already delivered the same message; see the module doc."""
    lease = held_lease()
    if lease is None:
        return await send()
    _ensure_reconciler(kind)
    scope = _STEP.get()
    store = store or (scope.store if scope is not None else None) or get_run_store()
    occurrence = occurrence if occurrence is not None else next_occurrence()
    digest = message_digest(kind, str(target), occurrence, text)
    ledger = OperationLedger(store)
    tool = tool_for(kind)
    for op in await ledger.list(lease.run_id):
        if op.tool == tool and op.state.value == "committed" and op.target.get("digest") == digest:
            log.info("notify_once: %s message %s already delivered; not sent again", kind,
                     occurrence)
            return "sent"
    op = await ledger.begin(lease.run_id, tool, {"digest": digest}, {"digest": digest},
                            lease.token, SEND_TIMEOUT_S,
                            lease_remaining_s=await lease.remaining_s())
    outcome = await send()
    if outcome == "sent":
        await ledger.commit(op, "delivered")
    elif outcome == "not_sent":
        await ledger.fail(op, "the service refused the message")
    else:
        log.warning("notify_once: %s message %s may or may not have been delivered; "
                    "left for reconciliation", kind, occurrence)
    return outcome
