"""services/provider_error.py — the readable, secret-free part of a provider's error.

The live check used to report every refusal as "Failed", so an operator could
not tell a bad key from a slow model (2026-12-23: Google answers a bad key with
HTTP 400, not 401). This module pulls the provider's own sentence out of the
error body and removes anything that could identify a key, an account or a URL.
"""
from __future__ import annotations

import json
import re
from typing import Any

MAX_MESSAGE_CHARS = 200

# Bodies are read only to find one sentence; never parse an unbounded one.
_MAX_BODY_CHARS = 20_000
_URL = re.compile(r"\b[a-z][a-z0-9+.\-]*://\S+", re.IGNORECASE)
_EMAIL = re.compile(r"\b[\w.+\-]+@[\w\-]+\.[\w.\-]+")
# Known key shapes, including a provider's own partly masked echo ("sk-ab***yz").
_KEY_SHAPE = re.compile(
    r"\b(?:sk|gsk|csk|nvapi|AQ|pk)[-_.][\w.*\-]{6,}|\bAIza[\w*\-]{6,}|\bBearer\s+\S+")
# Any other long unbroken run with a digit: keys, account ids, request ids.
# Hyphens and dots break the run, so model ids stay readable.
_LONG_TOKEN = re.compile(r"\b(?=\w*\d)\w{20,}\b")

_KEY_REFUSED = re.compile(
    r"valid api key|invalid auth key|(?:api|auth)[ _]key[^.]{0,40}(?:invalid|not valid|expired|not found)"
    r"|invalid (?:api|auth)[ _]?key|incorrect api key",
    re.IGNORECASE,
)


def _find_message(data: Any) -> str:
    """The first human sentence in the error shapes providers use."""
    if isinstance(data, list):  # Google's OpenAI-compatible surface wraps errors in a list
        return _find_message(data[0]) if data else ""
    if not isinstance(data, dict):
        return ""
    errors = data.get("errors")
    for value in (data.get("error"), errors[0] if isinstance(errors, list) and errors else None):
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, dict) and isinstance(value.get("message"), str):
            return value["message"]
    for field in ("message", "detail", "title"):
        if isinstance(data.get(field), str) and data[field].strip():
            return data[field]
    return ""


def redact(text: str, api_key: str | None = None) -> str:
    """*text* without the key, key-shaped strings, long ids, URLs or e-mail addresses."""
    if api_key:
        text = text.replace(api_key, "[hidden]")
    for pattern, label in ((_URL, "[link]"), (_EMAIL, "[hidden]"),
                           (_KEY_SHAPE, "[hidden]"), (_LONG_TOKEN, "[hidden]")):
        text = pattern.sub(label, text)
    return text


def provider_message(body: str, api_key: str | None = None) -> str:
    """The provider's own error sentence, safe to show an admin; "" when there is none.

    A body that is not JSON (an HTML error page) yields "": it says nothing useful
    and could carry anything.
    """
    try:
        message = _find_message(json.loads((body or "")[:_MAX_BODY_CHARS]))
    except (ValueError, RecursionError):
        return ""
    clean = " ".join(redact(message, api_key).split())
    return clean if len(clean) <= MAX_MESSAGE_CHARS else clean[:MAX_MESSAGE_CHARS - 1].rstrip() + "…"


def key_refused(message: str) -> bool:
    """True when the provider's sentence says the API key itself is the problem."""
    return bool(_KEY_REFUSED.search(message or ""))
