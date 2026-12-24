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
# The patterns below backtrack on hostile text, so they only ever see this much.
_MAX_REDACT_CHARS = 2_000
_MIN_KEEP_CHARS = 8
_HIDDEN = "[hidden]"
_Rules = tuple[tuple[re.Pattern[str], str], ...]
# Applied to the whole text, whatever it contains.
_ALWAYS: _Rules = (
    (re.compile(r"\b[a-z][a-z0-9+.\-]*://\S+", re.IGNORECASE), "[link]"),
    (re.compile(r"\b[\w.+\-]+@[\w\-]+\.[\w.\-]+"), _HIDDEN),
    # A provider's own masked echo of the key ("3f9a****c1d2").
    (re.compile(r"\S*\*{3,}\S*"), _HIDDEN),
    (re.compile(r"\bBearer\s+\S+", re.IGNORECASE), _HIDDEN),
    (re.compile(r"(?<![A-Za-z0-9])(?:sk|gsk|csk|nvapi|aq|pk|hf|org|proj)[-_.][\w.\-]{6,}|\bAIza[\w\-]{6,}",
                re.IGNORECASE), _HIDDEN),
)
# Broad enough to hide a model id too, so the one we asked for is left out of these.
_BROAD: _Rules = (
    # Addresses: IPv4, and host names of three or more labels.
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b(?::\d+)?"), "[address]"),
    (re.compile(r"\b(?:[a-z0-9\-]+\.){2,}[a-z]{2,6}\b(?::\d+)?", re.IGNORECASE), "[address]"),
    # Any other long run with a digit: keys, UUIDs, account and request ids.
    (re.compile(r"(?<![\w+/=.\-])(?=[\w+/=.\-]*\d)[\w+/=.\-]{20,}"), _HIDDEN),
)

# Only wording that blames the key itself: "a valid API key but ..." must not match.
_KEY_REFUSED = re.compile(
    r"(?:pass|provide|use|supply) a valid api[ _]?key"
    r"|(?:api|auth)[ _]?key\b[^.,:;]{0,30}\b(?:invalid|not valid|expired)\b"
    r"|(?:api|auth)[ _]?key not found"
    r"|(?:invalid|incorrect) (?:api|auth)[ _]?key",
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


def redact(text: str, api_key: str | None = None, keep: str = "") -> str:
    """*text* without keys, long ids, addresses, URLs or e-mail addresses.

    *keep* is the model id we asked for, which looks like a long id. It is shown only
    where it stands alone, and only when too long to split a secret into short pieces.
    """
    if api_key:
        text = text.replace(api_key, _HIDDEN)
    if len(text) > _MAX_REDACT_CHARS:
        # Drop the word the cut went through: half a token no longer looks like one.
        text = re.sub(r"\S*\Z", "", text[:_MAX_REDACT_CHARS])
    for pattern, label in _ALWAYS:
        text = pattern.sub(label, text)
    alone = rf"(?<![\w+/=.\-])({re.escape(keep)})(?![\w+/=\-]|\.\w)"
    parts = re.split(alone, text) if len(keep) >= _MIN_KEEP_CHARS else [text]
    for pattern, label in _BROAD:
        parts[::2] = [pattern.sub(label, part) for part in parts[::2]]  # odd items are *keep*
    return "".join(parts)


def provider_message(body: str, api_key: str | None = None, model: str = "") -> str:
    """The provider's own error sentence, safe to show an admin; "" when there is none.

    A body that is not JSON (an HTML error page) yields "": it says nothing useful
    and could carry anything.
    """
    try:
        message = _find_message(json.loads((body or "")[:_MAX_BODY_CHARS]))
    except (ValueError, RecursionError):
        return ""
    # JSON may escape half a character pair, which no response could then encode.
    message = message.encode("utf-8", "replace").decode("utf-8")
    clean = " ".join(redact(message, api_key, model).split())
    return clean if len(clean) <= MAX_MESSAGE_CHARS else clean[:MAX_MESSAGE_CHARS - 1].rstrip() + "…"


def key_refused(message: str) -> bool:
    """True when the provider's sentence says the API key itself is the problem."""
    return bool(_KEY_REFUSED.search(message or ""))
