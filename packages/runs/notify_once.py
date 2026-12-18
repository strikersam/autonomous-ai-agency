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
  notification services cannot be queried, so the run parks for a person. Until then a
  retry of the same step (without a crash) does not send it again either.

When the run lease has less time left than ``SEND_TIMEOUT_S``, the operation is recorded
with a shorter timeout (half the time left). A worker that lost the lease (taken over or
expired) gets ``FencedOut`` and sends nothing: the new holder replays the step.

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
from packages.runs.store import FencedOut, RunStore, get_run_store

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


def op_timeout(default_s: float, lease_remaining_s: float) -> float | None:
    """The timeout to record a side effect with: *default_s*, shortened to half the lease
    time left so ``OperationLedger.begin`` accepts it under a short ``RUNS_LEASE_TTL_SEC``.

    None under 2 s left. A held lease never gets that low (the shortest allowed TTL,
    10 s, is renewed every ~3 s), so None means the lease is lost: ``remaining_s`` is 0
    once another worker holds it or it has expired. The caller then raises ``FencedOut``
    and never sends without the guard.
    """
    budget = lease_remaining_s / 2
    if budget < 1.0:
        return None
    return min(default_s, budget)


def find_op(ops: list, tool: str, digest: str):
    """The latest ``committed`` or still-open op for this digest, or None."""
    live = [op for op in ops if op.tool == tool and op.target.get("digest") == digest
            and op.state.value in ("committed", "executing", "pending")]
    return live[-1] if live else None


async def send_once(kind: str, target: str, text: str,
                    send: Callable[[], Awaitable[SendOutcome | tuple[SendOutcome, str]]], *,
                    occurrence: str | None = None,
                    store: RunStore | None = None) -> SendOutcome:
    """Call *send* unless this step already delivered the same message; see the module doc."""
    outcome, _ = await send_once_receipt(kind, target, text, send, occurrence=occurrence,
                                         store=store)
    return outcome


async def send_once_receipt(kind: str, target: str, text: str,
                            send: Callable[[], Awaitable[SendOutcome | tuple[SendOutcome, str]]],
                            *, occurrence: str | None = None,
                            store: RunStore | None = None) -> tuple[SendOutcome, str | None]:
    """``send_once`` that also returns the receipt *send* gave (or the stored one on replay).

    *send* may return ``(outcome, receipt)``; the receipt (a message id: never the text or
    a secret) is kept on the committed operation.
    """
    lease = held_lease()
    if lease is None:
        return _split(await send())
    _ensure_reconciler(kind)
    scope = _STEP.get()
    store = store or (scope.store if scope is not None else None) or get_run_store()
    occurrence = occurrence if occurrence is not None else next_occurrence()
    digest = message_digest(kind, str(target), occurrence, text)
    ledger = OperationLedger(store)
    tool = tool_for(kind)
    prior = find_op(await ledger.list(lease.run_id), tool, digest)
    if prior is not None and prior.state.value == "committed":
        log.info("notify_once: %s message %s already delivered; not sent again", kind, occurrence)
        return "sent", prior.result_ref
    if prior is not None:  # an earlier attempt's outcome is unknown: recovery decides
        log.warning("notify_once: %s message %s may already have been delivered; not sent "
                    "again", kind, occurrence)
        return "unknown", None
    timeout = op_timeout(SEND_TIMEOUT_S, await lease.remaining_s())
    if timeout is None:  # the lease is lost (taken over or expired): this worker must stop
        raise FencedOut(f"run {lease.run_id}: lease lost; {kind} message not sent")
    op = await ledger.begin(lease.run_id, tool, {"digest": digest}, {"digest": digest},
                            lease.token, timeout, lease_remaining_s=await lease.remaining_s())
    outcome, receipt = _split(await send())
    if outcome == "sent":
        await ledger.commit(op, receipt or "delivered")
    elif outcome == "not_sent":
        await ledger.fail(op, "the service refused the message")
    else:
        log.warning("notify_once: %s message %s may or may not have been delivered; "
                    "left for reconciliation", kind, occurrence)
    return outcome, receipt


def _split(result: SendOutcome | tuple[SendOutcome, str]) -> tuple[SendOutcome, str | None]:
    if isinstance(result, tuple):
        return result[0], result[1]
    return result, None
