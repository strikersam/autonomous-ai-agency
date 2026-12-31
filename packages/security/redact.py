"""packages/security/redact.py — strip secrets out of strings before they reach a log line.

Never log a raw connection string: CLAUDE.md's constitution requires secrets
stay env-only, and a ``mongodb(+srv)://`` (or postgres/mysql/amqp/redis) URI
carries its password inline as ``user:pass@host``. This is the one shared
place that knows how to strip that, so every caller gets the same coverage
instead of each module reimplementing — and under-covering — its own regex.

Also the one home for the secret-value and PII patterns: the governance audit
trail and every agent memory store (``redact_secrets``) redact with the same
list, so a token pattern added here is covered everywhere at once.
"""
from __future__ import annotations

import re

# Userinfo segment of a URI: scheme://user:pass@host/...
_USERINFO_RE = re.compile(r"://[^/@]+@")

# Query-string parameters that carry a secret value even when the userinfo
# segment is already clean — MongoDB's tlsCertificateKeyFilePassword is the
# motivating case, but the same shape covers any *password/*pwd/*secret
# parameter name a driver might add.
_SECRET_QUERY_PARAM_RE = re.compile(r"(?i)([?&][\w.]*(?:password|pwd|secret)[\w.]*=)[^&]*")


# The same two inside free text, where a URL ends at the first blank: without that stop,
# "http://localhost:8001 answers … @app.get" lost everything in between.
_USERINFO_IN_TEXT_RE = re.compile(r"://[^/@\s]+@")
_SECRET_QUERY_PARAM_IN_TEXT_RE = re.compile(r"(?i)([?&][\w.]*(?:password|pwd|secret)[\w.]*=)[^&\s]*")


# Database addresses with a raw "/", "?", "#" or "@" in the password. The patterns above
# stop at the first of those and leave the rest readable. An "@" after the credentials is
# rare in these schemes, so everything up to the last one counts as credentials; an http
# address may carry one in its path ("/@scope/pkg") and keeps the narrower rule.
_DB_ADDRESS = (
    r"((?:mongodb|rediss?|valkeys?|postgres(?:ql)?|mysql|mariadb|amqps?)(?:\+\w+)?://)"
)
# A single quote is common in passwords, so it closes a value only where another key follows.
_CLOSING_QUOTE = r"\"(?:[\s,:;})\]]|\Z)|',\s*['\"][\w.\-]+['\"]\s*:"
# Ends at a blank, a closing quote, or the next address in a joined list.
_DB_URL_IN_TEXT_RE = re.compile(
    r"(?i)" + _DB_ADDRESS + r"((?:(?!" + _CLOSING_QUOTE + r"|[,;][a-z][a-z0-9+.\-]{0,30}://)\S)*)"
)
# A whole-string address may hold blanks in its password. "host:6379 is down" is not one.
_BARE_DB_URL_RE = re.compile(
    r"(?i)\A\s*" + _DB_ADDRESS + r"([^\s/@:,\[]*:(?!\d{1,5}(?:[\s/?,]|\Z))[^\r\n]*)"
)


# A named value before the "@": the "@" may belong to that value, not to the credentials.
_NAMED_VALUE_RE = re.compile(r"(?i)[?&;][\w.\-]*=|(?:token|secret|password|pwd|api[_-]?key)[=:]")
# An "@" followed by something shaped like a complete host.
_AT_HOST_RE = re.compile(r"@(?=(?:[\w.\-]+|\[[0-9a-fA-F:.]+\])(?::\d+)?(?:[/?,]|\Z))")
_NEXT_DB_ADDRESS_RE = re.compile(r"(?i)[\s,;]" + _DB_ADDRESS)
# A later "@" with a port or path after its host. An email address in the message has neither.
_AT_SERVER_RE = re.compile(r"@(?=(?:[\w.\-]+|\[[0-9a-fA-F:.]+\])(?::\d|/))")


def _mask_db_address(scheme: str, body: str, at: int) -> str:
    """Hide the credentials that end at the "@" in position *at* (-1: there are none)."""
    if at < 0:
        return scheme + body
    if _NAMED_VALUE_RE.search(body, 0, at):
        # Showing what follows the "@" could show the end of a secret, so show nothing.
        return f"{scheme}***/?password=***"
    return f"{scheme}***:***@{body[at + 1:]}"


def _mask_db_userinfo(match: re.Match[str]) -> str:
    """Mask a database address up to its last "@"."""
    # Searched here, not in the pattern: a pattern that looks for the last "@" rescans the
    # same text once per address.
    return _mask_db_address(match.group(1), match.group(2), match.group(2).rfind("@"))


def _mask_bare_db_userinfo(match: re.Match[str]) -> str:
    """Same, for an address with blanks: a later "@" may belong to the words after it."""
    body = match.group(2)
    following = _NEXT_DB_ADDRESS_RE.search(body)
    end = following.start() if following and "@" in body[:following.start()] else len(body)
    host = _AT_HOST_RE.search(body, 0, end)
    if not host:
        return _mask_db_address(match.group(1), body, body.rfind("@", 0, end))
    at = host.start()
    # The first host may be a piece of the password ("ab@cd/e f@host:6379"). Losing some
    # message text is better than showing it. Another address starts its own credentials.
    for later in _AT_SERVER_RE.finditer(body, at + 1, end):
        at = later.start()
    return _mask_db_address(match.group(1), body, at)


def redact_connection_url(url: str) -> str:
    """Strip embedded credentials from a connection URI before logging it.

    Covers both the ``user:pass@host`` userinfo segment and secret-bearing
    query parameters, leaving the host, database, and non-secret parameters
    visible for debugging.
    """
    redacted = _BARE_DB_URL_RE.sub(_mask_bare_db_userinfo, url)
    redacted = _DB_URL_IN_TEXT_RE.sub(_mask_db_userinfo, redacted)
    redacted = _USERINFO_RE.sub("://***:***@", redacted)
    redacted = _SECRET_QUERY_PARAM_RE.sub(r"\1***", redacted)
    return redacted


# Secret-shaped values that appear inside otherwise innocent strings — a shell
# command, a URL, a diff. Keyed on the vendor prefixes this repo actually
# handles plus generic bearer/assignment forms. Vendor prefixes need no letter
# or digit before them, not a word boundary: "_" is a word character, so ``\b``
# missed a token glued on with an underscore (``f_ghp_…``, ``KEY_sk-…``), while
# a preceding letter still blocks false hits such as ``disk-…``.
_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{16,}"),            # GitHub tokens
    re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9\-_]{16,}"),                 # OpenAI-style
    re.compile(r"(?<![A-Za-z0-9])nvapi-[A-Za-z0-9\-_]{16,}"),              # NVIDIA NIM
    re.compile(r"(?<![A-Za-z0-9])csk-[A-Za-z0-9\-_]{16,}"),                # Cerebras
    re.compile(r"(?<![A-Za-z0-9])gsk_[A-Za-z0-9]{16,}"),                   # Groq
    re.compile(r"(?<![A-Za-z0-9])e2b_[A-Za-z0-9]{16,}"),                   # E2B
    re.compile(r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9\-_]{16,}"),             # Anthropic
    re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])"),            # AWS access key id
    # AWS secret access key in key=value, key: value and JSON forms; the 40-char
    # value is group 1 (the name stays readable).
    re.compile(
        r"(?i)\b(?:aws[_-]?secret[_-]?access[_-]?key|secret[_-]?access[_-]?key)\b[\"']?\s*[=:]\s*[\"']?"
        r"([A-Za-z0-9/+=]{40})(?![A-Za-z0-9/+=])"
    ),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9\-._~+/]{16,}"),
    re.compile(
        r"(?i)\b(?:token|secret|password|api[_-]?key)\b\s*[=:]\s*[\"']?([^\s\"'&]{8,})"
    ),
)


# Personally-identifiable values that are not secrets but must not linger in a
# stored audit row. Kept deliberately narrow: a US SSN and a payment-card
# number. Email and phone are *excluded* on purpose — the audit event
# legitimately records an owner identity (frequently an email), so a blanket
# email/phone redaction would gut the trail's debuggability for near-zero gain,
# and both shapes are far too common in ordinary tool arguments to redact
# safely. SSNs are matched only in their separated form (a bare run of nine
# digits collides with too many innocent ids), and card numbers are
# Luhn-validated so a 16-digit order ref or snowflake id is not mistaken for a
# PAN.
_SSN_RE = re.compile(r"\b\d{3}[-\s]\d{2}[-\s]\d{4}\b")
_CARD_CANDIDATE_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")


def _luhn_ok(digits: str) -> bool:
    """True when ``digits`` (bare, no separators) satisfies the Luhn checksum."""
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = ord(ch) - 48
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _redact_pii(text: str) -> str:
    """Redact SSNs and Luhn-valid payment-card numbers from a string.

    Runs after the secret-value pass in :func:`_scrub_text`. A card candidate
    is only redacted when its digits (separators stripped) pass Luhn, keeping
    false positives on ordinary long numbers negligible.
    """

    def _card(match: re.Match[str]) -> str:
        digits = re.sub(r"[ -]", "", match.group(0))
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            return "***"
        return match.group(0)

    redacted = _CARD_CANDIDATE_RE.sub(_card, text)
    redacted = _SSN_RE.sub("***", redacted)
    return redacted


def redact_secrets(text: str) -> str:
    """Strip secret-shaped substrings and PII from free text before it is persisted.

    Covers connection-URI credentials, vendor API tokens, bearer headers,
    ``key=value`` secret assignments, SSNs and Luhn-valid card numbers. Used on
    every write into agent memory: a lesson built from a failed step's error
    text is exactly where a leaked token would otherwise land on disk.
    """
    if not text:
        return text
    redacted = _DB_URL_IN_TEXT_RE.sub(_mask_db_userinfo, text)
    redacted = _USERINFO_IN_TEXT_RE.sub("://***:***@", redacted)
    redacted = _SECRET_QUERY_PARAM_IN_TEXT_RE.sub(r"\1***", redacted)
    for pattern in _VALUE_PATTERNS:
        redacted = pattern.sub(
            lambda m: m.group(0).replace(m.group(1), "***") if m.groups() else "***",
            redacted,
        )
    return _redact_pii(redacted)
