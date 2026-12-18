"""packages/runs/write_once.py — a remote write made inside a run step, done at most once.

``send_once`` (``notify_once.py``) covers fire-and-forget messages. A remote write whose
answer the caller needs (the issue a ``create_issue`` opened) also has to give that
answer back when a replayed step finds the write already done: the ledger keeps the
small, non-secret part of it (``keep``) as the operation's ``result_ref``.

Outside a run ``write`` is just called. Inside one:

* the write raised one of *refused* (the service answered with an error, or the
  connection was never made): the operation fails, so the step may write again;
* it raised anything else (a timeout after the request left): the operation stays
  ``executing`` for recovery to reconcile, and the error propagates;
* it returned: the operation is committed with the kept fields.
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Awaitable, Callable

from packages.runs import notify_once
from packages.runs.operations import OperationLedger

log = logging.getLogger("qwen-proxy")

WRITE_TIMEOUT_S = 60.0


def _digest(tool: str, action: dict[str, Any], occurrence: str) -> str:
    raw = json.dumps({"tool": tool, "action": action, "occurrence": occurrence},
                     sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def write_once(tool: str, action: dict[str, Any],
                     write: Callable[[], Awaitable[dict[str, Any]]], *,
                     refused: tuple[type[BaseException], ...] = (),
                     keep: tuple[str, ...] = ("id", "number", "html_url"),
                     target: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run *write* unless this step occurrence already committed it; see the module doc.

    *action* identifies the write (it is hashed, not stored); *target* is stored on the
    operation for a reconciler (keep it free of secrets).
    """
    lease = notify_once.held_lease()
    if lease is None:
        return await write()
    scope = notify_once._STEP.get()
    store = (scope.store if scope is not None else None) or notify_once.get_run_store()
    digest = _digest(tool, action, notify_once.next_occurrence())
    ledger = OperationLedger(store)
    for op in await ledger.list(lease.run_id):
        if op.tool == tool and op.state.value == "committed" and op.target.get("digest") == digest:
            log.info("write_once: %s already done by an earlier attempt; not repeated", tool)
            return {**json.loads(op.result_ref or "{}"), "replayed": True}
    op = await ledger.begin(lease.run_id, tool, {"digest": digest},
                            {**(target or {}), "digest": digest}, lease.token, WRITE_TIMEOUT_S,
                            lease_remaining_s=await lease.remaining_s())
    try:
        result = await write()
    except refused as exc:
        await ledger.fail(op, f"refused: {type(exc).__name__}")
        raise
    kept = {k: result.get(k) for k in keep if isinstance(result, dict) and k in result}
    await ledger.commit(op, json.dumps(kept, default=str))
    return result
