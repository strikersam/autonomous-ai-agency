"""packages/gateway/body_encoding.py — repair JSON bodies sent in Windows code pages.

Windows PowerShell 5 (``Invoke-RestMethod``) sends a string body as
CP1252/Latin-1, not UTF-8, so any non-ASCII prompt ("café", Vietnamese, …)
arrives as invalid UTF-8 and the chat handler answers 400 "Invalid JSON body".

This pure-ASGI middleware touches only a JSON request on an API prefix whose
body is *not* valid UTF-8: it re-decodes it as CP1252 (then Latin-1) and, if
the result parses as JSON, forwards it re-encoded as UTF-8. A valid UTF-8 body
is passed through byte-for-byte, so well-behaved clients see no change.
"""

from __future__ import annotations

import json
import logging

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger("qwen-proxy")

_PREFIXES = ("/v1/", "/api/", "/agent/")
_FALLBACK_ENCODINGS = ("cp1252", "latin-1")


def repair_json_body(body: bytes) -> bytes | None:
    """Return *body* re-encoded as UTF-8 when it is mis-encoded JSON, else ``None``."""
    try:
        body.decode("utf-8")
        return None
    except UnicodeDecodeError:
        pass
    for encoding in _FALLBACK_ENCODINGS:
        try:
            text = body.decode(encoding)
            json.loads(text)
        except (UnicodeDecodeError, ValueError):
            continue
        return text.encode("utf-8")
    return None


class BodyEncodingRepairMiddleware:
    """See the module docstring."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not _applies(scope):
            await self.app(scope, receive, send)
            return
        body, more = await _read_body(receive)
        fixed = repair_json_body(body)
        if fixed is not None:
            log.info("Repaired a non-UTF-8 JSON body on %s", scope.get("path", ""))
            body = fixed
            scope = _with_length(scope, len(body))
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await more()

        await self.app(scope, replay, send)


def _applies(scope: Scope) -> bool:
    if scope["type"] != "http" or scope.get("method") not in ("POST", "PUT", "PATCH"):
        return False
    if not scope.get("path", "").startswith(_PREFIXES):
        return False
    return "application/json" in Headers(scope=scope).get("content-type", "").lower()


async def _read_body(receive: Receive) -> tuple[bytes, Receive]:
    """Drain the request body; return it and a receive for messages after it."""
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] != "http.request":
            # A disconnect before the body finished: hand it on unchanged.
            async def after() -> Message:
                return message

            return b"".join(chunks), after
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            return b"".join(chunks), receive


def _with_length(scope: Scope, length: int) -> Scope:
    headers = [(k, v) for k, v in scope["headers"] if k.lower() != b"content-length"]
    headers.append((b"content-length", str(length).encode("ascii")))
    return {**scope, "headers": headers}
