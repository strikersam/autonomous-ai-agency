"""packages/runs/notify_telegram.py — Telegram sends made inside a run, sent at most once.

The bot's send helpers call ``in_run()`` first. Outside a composition step they keep
their own code path unchanged (CLAUDE.md rule 1); inside one they send through
``post_once``, which records the send in the run's operation ledger
(``packages/runs/notify_once.py``), so a recovered step does not repeat a message it
already delivered.

How a failed post is classified matters: ``not_sent`` lets a later attempt send again,
so it is used only when Telegram cannot have accepted the message (it answered with an
error, or the connection was never made). A timeout or dropped connection after the
request left is ``unknown``.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx

from packages.runs import notify_once

log = logging.getLogger("qwen-proxy")

_API = "https://api.telegram.org/bot{token}/sendMessage"
_PENDING: set[asyncio.Task] = set()  # scheduled sends, kept alive until they finish
_client_factory = httpx.AsyncClient  # replaced in tests


def in_run() -> bool:
    """True when this coroutine runs inside a composition step holding the run lease."""
    return notify_once.held_lease() is not None


def classify_error(exc: BaseException) -> notify_once.SendOutcome:
    """``not_sent`` only when the request cannot have reached Telegram."""
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return "not_sent"
    return "unknown"


def _identity(payload: dict[str, Any]) -> str:
    """What makes two sends the same message: everything except the chat id."""
    return json.dumps({k: v for k, v in payload.items() if k != "chat_id"}, sort_keys=True,
                      default=str)


async def post_once(bot_token: str, chat_id: Any, payload: dict[str, Any], *,
                    timeout: float = 10.0,
                    occurrence: str | None = None) -> httpx.Response | None:
    """Send *payload* once per step occurrence; the response, or None when none was received.

    When the ledger shows the message already delivered (a replayed step), a stand-in 200
    response carrying the stored message id, so callers count it as delivered.
    """
    response: dict[str, httpx.Response] = {}

    async def send() -> tuple[notify_once.SendOutcome, str]:
        try:
            async with _client_factory(timeout=timeout) as client:
                r = await client.post(_API.format(token=bot_token), json=payload)
        except Exception as exc:  # noqa: BLE001 — classified, never re-raised to the bot
            outcome = classify_error(exc)
            log.warning("telegram send in a run failed (%s): %s", outcome, type(exc).__name__)
            return outcome, ""
        response["r"] = r
        return ("sent" if r.status_code == 200 else "not_sent"), _message_id(r)

    outcome, receipt = await notify_once.send_once_receipt(
        "telegram", str(chat_id), _identity(payload), send, occurrence=occurrence)
    if "r" in response:
        return response["r"]
    if outcome == "sent":  # delivered by an earlier attempt: report it as delivered
        result = {"message_id": int(receipt)} if (receipt or "").isdigit() else {}
        return httpx.Response(200, json={"ok": True, "result": result},
                              request=httpx.Request("POST", "https://api.telegram.org/"))
    return None


def _message_id(r: httpx.Response) -> str:
    try:
        return str(((r.json() or {}).get("result") or {}).get("message_id") or "")
    except ValueError:
        return ""


def schedule_once(bot_token: str, chat_id: Any, payload: dict[str, Any], *,
                  timeout: float = 5.0) -> bool:
    """Start ``post_once`` from synchronous code running on the event loop's thread.

    The occurrence is taken now, so sends keep their call order. False when there is no
    running loop here (the caller then keeps its own path).
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    occurrence = notify_once.next_occurrence()
    task = loop.create_task(post_once(bot_token, chat_id, payload, timeout=timeout,
                                      occurrence=occurrence))
    _PENDING.add(task)
    task.add_done_callback(_finished)
    return True


def _finished(task: asyncio.Task) -> None:
    _PENDING.discard(task)
    if not task.cancelled() and task.exception() is not None:
        log.warning("telegram send in a run did not complete: %s",
                    type(task.exception()).__name__)
