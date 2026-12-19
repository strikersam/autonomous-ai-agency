"""packages/config/inference_settings.py — the operator's inference privacy mode.

``PROVIDER_PRIVACY_MODE`` decides which model providers any LLM call in the agency may
reach (enforced in ``packages/ai/inference_policy.py``):

* ``local_only``: local inference only; no model request leaves the machine.
* ``local_first_free_cloud`` (default): local first, then verified free cloud tiers.
  The default because a cloud deploy has no local model: ``local_only`` there refuses
  every call, and the operator's PC behind a tunnel does not count as local.
* ``explicit_paid``: every configured provider, paid ones included, still subject to
  ``ALLOW_PAID_BRAIN`` and the stored provider policy.

Read on every call so a Platform Controls change applies at once. A value that is not one
of the three fails closed to ``local_only``.

``LOCAL_MODEL_MAX_CONCURRENCY`` bounds concurrent requests to one local inference server.
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger("qwen-proxy")

LOCAL_ONLY = "local_only"
LOCAL_FIRST_FREE_CLOUD = "local_first_free_cloud"
EXPLICIT_PAID = "explicit_paid"
PRIVACY_MODES: tuple[str, ...] = (LOCAL_ONLY, LOCAL_FIRST_FREE_CLOUD, EXPLICIT_PAID)
DEFAULT_PRIVACY_MODE = LOCAL_FIRST_FREE_CLOUD


def privacy_mode() -> str:
    """The live ``PROVIDER_PRIVACY_MODE``; unset means the default, invalid fails closed."""
    raw = os.environ.get("PROVIDER_PRIVACY_MODE", "").strip().lower().replace("-", "_")
    if not raw:
        return DEFAULT_PRIVACY_MODE
    if raw in PRIVACY_MODES:
        return raw
    log.warning("PROVIDER_PRIVACY_MODE=%r is not a known mode; failing closed to %s",
                raw, LOCAL_ONLY)
    return LOCAL_ONLY


def privacy_mode_is_valid() -> bool:
    """False when the variable is set to something that is not a known mode."""
    raw = os.environ.get("PROVIDER_PRIVACY_MODE", "").strip().lower().replace("-", "_")
    return not raw or raw in PRIVACY_MODES


def local_model_max_concurrency() -> int:
    """``LOCAL_MODEL_MAX_CONCURRENCY``: requests in flight to one local server, 1 to 64."""
    raw = os.environ.get("LOCAL_MODEL_MAX_CONCURRENCY", "").strip()
    try:
        value = int(raw) if raw else 2
    except ValueError:
        value = 2
    return min(max(value, 1), 64)


def ollama_probe_base_url() -> str:
    """Base URL the local inference status page probes for Ollama (never a secret)."""
    return (os.environ.get("OLLAMA_BASE") or os.environ.get("OLLAMA_BASE_URL")
            or "http://localhost:11434").strip().rstrip("/")
