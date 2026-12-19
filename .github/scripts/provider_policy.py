"""
.github/scripts/provider_policy.py — Read the durable provider policy from the
backend API with a hard failsafe: allow_paid=False when the API is unreachable.

CI scripts (generate_context, apply_review, review_agent, ci-failure-autofix)
import this to decide whether paid LLM providers (Anthropic) may be used.

Usage:
    from provider_policy import allow_paid
    if not allow_paid():
        print("Paid providers are disabled by policy — using free models only")

Failsafe hierarchy:
  1. Call GET /api/providers/policy on the backend (respects env: BACKEND_URL);
     use ``allow_paid_effective`` when the backend reports it (paid needs both the
     stored allow_paid AND PROVIDER_PRIVACY_MODE=explicit_paid).
  2. Otherwise PROVIDER_POLICY_ALLOW_PAID=true AND PROVIDER_PRIVACY_MODE=explicit_paid.
  3. Default: False (never allow paid).

``privacy_mode()`` reports the backend's mode. CI fails closed to local_only when the mode is
missing or unknown (the backend's own default is local_first_free_cloud).
"""
from __future__ import annotations

import json
import logging
import os
import sys
import urllib.request

log = logging.getLogger("provider_policy")

BACKEND_URL = os.environ.get(
    "BACKEND_URL",
    os.environ.get("API_BASE_URL", "http://localhost:8001"),
).rstrip("/")

POLICY_CACHE: dict | None = None


def _fetch_policy() -> dict:
    """Fetch the provider policy from the backend API. Never raises."""
    global POLICY_CACHE
    if POLICY_CACHE is not None:
        return POLICY_CACHE

    url = f"{BACKEND_URL}/api/providers/policy"
    try:
        if not url.startswith(("https://", "http://")):  # never file:// or a custom scheme
            raise ValueError("BACKEND_URL is not http(s)")  # -> the env fallback below
        req = urllib.request.Request(url, method="GET")
        req.add_header("Accept", "application/json")
        with urllib.request.urlopen(req, timeout=10) as resp:  # nosec B310 — scheme checked above
            data = json.loads(resp.read().decode())
            mode = _valid_mode(data.get("privacy_mode"))
            if "allow_paid_effective" in data:
                allow = bool(data.get("allow_paid_effective"))
            else:  # an older backend: the stored switch alone, still gated by the mode
                allow = bool(data.get("allow_paid", False)) and mode == "explicit_paid"
            POLICY_CACHE = {"allow_paid": allow, "privacy_mode": mode}
            log.info("Provider policy fetched from %s: allow_paid=%s", url, allow)
            return POLICY_CACHE
    except Exception:
        # Failsafe: check env var, default to False
        env_val = os.environ.get("PROVIDER_POLICY_ALLOW_PAID", "").strip().lower()
        mode = _valid_mode(os.environ.get("PROVIDER_PRIVACY_MODE"))
        allow = env_val in ("1", "true", "yes", "on") and mode == "explicit_paid"
        POLICY_CACHE = {"allow_paid": allow, "privacy_mode": mode}
        log.info(
            "Provider policy API unreachable — using env fallback: allow_paid=%s",
            allow,
        )
        return POLICY_CACHE


_MODES = ("local_only", "local_first_free_cloud", "explicit_paid")


def _valid_mode(raw: object) -> str:
    """A known privacy mode; unset or unknown fails closed to local_only."""
    value = str(raw or "").strip().lower().replace("-", "_")
    return value if value in _MODES else "local_only"


def privacy_mode() -> str:
    """The inference privacy mode the agency runs under; local_only if the backend omits it."""
    return str(_fetch_policy().get("privacy_mode", "local_only"))


def allow_paid() -> bool:
    """Return True if paid providers (Anthropic) are allowed by policy."""
    return bool(_fetch_policy().get("allow_paid", False))


def reset_cache() -> None:
    """Reset the cached policy (test helper)."""
    global POLICY_CACHE
    POLICY_CACHE = None
