"""services/operator_brain_live.py — is the operator's self-hosted brain answering now?

Agent work (the internal agent's coding loop, and the surfaces that resolve an
endpoint through ``resolve_provider_for``) calls one endpoint directly, with no
failover chain behind it. Choosing the operator's home PC there is only safe while
the PC is on, so :func:`live_operator_endpoint` probes it first and answers
``None`` when it is off; callers then keep their cloud default.

While the operator's brain is the one in use, it is not held to the cloud-sized
phase timeout either: :func:`local_brain_serving` lets the orchestrator skip it
(2026-12-13, "no limits for local models").
"""
from __future__ import annotations

import logging
import time

import httpx

from services.operator_brain_provider import operator_local_brain

log = logging.getLogger("qwen-proxy")

_PROBE_TTL_SEC = 30.0
_PROBE_TIMEOUT_SEC = 5.0
# ((api root, model) probed, answered, when) — one operator brain at a time.
_NOT_PROBED: tuple[tuple[str, str], bool, float] = (("", ""), False, 0.0)
_probe = _NOT_PROBED


def _api_root(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    return base[: -len("/v1")] if base.endswith("/v1") else base


def _probe_key(brain: dict[str, str]) -> tuple[str, str]:
    """What a probe result is about: switching the model at one URL needs a new probe."""
    return _api_root(brain["base_url"]), str(brain.get("default_model") or "")


def _auth_headers(brain: dict[str, str]) -> dict[str, str] | None:
    key = str(brain.get("api_key") or "").strip()
    return {"Authorization": f"Bearer {key}"} if key else None


def _has_model(body: object, model: str) -> bool:
    """Whether an ``/api/tags`` *body* lists *model*; True when it cannot tell.

    Ollama answers with an empty list when its models folder was moved, and every
    call then 404s (2026-12-22). An untagged name that is not listed may be an
    alias the operator's proxy resolves (``qwen3.6-35b``), so it is no evidence.
    """
    entries = body.get("models") if isinstance(body, dict) else None
    if not model or not isinstance(entries, list):
        return True
    if not entries:
        return False
    wanted = model.lower()
    names = {str(e.get(k) or "").lower() for e in entries if isinstance(e, dict) for k in ("name", "model")}
    return ":" not in wanted or wanted in names


async def _answers(root: str, headers: dict[str, str] | None, model: str = "") -> bool:
    """Whether the brain at *root* is up and has *model* installed."""
    # The URL is the operator's own provider record, the same endpoint the agent
    # is about to call; redirects are not followed.
    try:
        async with httpx.AsyncClient(timeout=_PROBE_TIMEOUT_SEC) as client:
            resp = await client.get(f"{root}/api/tags", headers=headers)
        if resp.status_code != 200:
            return False
    except httpx.HTTPError as exc:
        log.info("operator brain at %s is not answering: %s", root, type(exc).__name__)
        return False
    try:
        body = resp.json()
    except ValueError:
        return True  # 200 without JSON: not an Ollama listing, so no evidence
    installed = _has_model(body, model)
    if not installed:
        log.warning("operator brain at %s is up but %s is not installed", root, model)
    return installed


async def live_operator_brain() -> dict[str, str] | None:
    """The operator's default self-hosted provider record when it answers, else ``None``.

    The probe result is cached for 30 s, so a busy agency probes at most twice a minute.
    """
    global _probe
    brain = operator_local_brain()
    if not brain:
        return None
    key = _probe_key(brain)
    probed, ok, at = _probe
    if probed != key or time.time() - at >= _PROBE_TTL_SEC:
        root, model = key
        ok = await _answers(root, _auth_headers(brain), model)
        _probe = (key, ok, time.time())
    return brain if ok else None


async def live_operator_endpoint() -> tuple[str, dict[str, str] | None, str | None] | None:
    """``(openai_base_url, auth_headers, model)`` of the live operator brain, else ``None``."""
    brain = await live_operator_brain()
    if brain is None:
        return None
    base = _api_root(brain["base_url"]) + "/v1"
    return base, _auth_headers(brain), (brain.get("default_model") or None)


def local_brain_serving() -> bool:
    """True when the operator's self-hosted brain is chosen and its last probe answered.

    Sync and cheap: it reads the cached record and the cached probe, never the network.
    Until a probe has seen the brain answer, the cloud limits stay on.
    """
    brain = operator_local_brain()
    if not brain:
        return False
    probed, ok, _ = _probe
    return ok and probed == _probe_key(brain)


def operator_brain_status() -> dict[str, object]:
    """Which stored provider is the operator's brain, and whether it is serving.

    Non-secret (no URL, no key): the Providers screen uses it to badge that row,
    because the routing list it reads never includes the operator's home PC.
    """
    brain = operator_local_brain()
    return {
        "provider_id": brain["provider_id"] if brain else None,
        "serving": local_brain_serving(),
    }


def reset_probe() -> None:
    """Forget the cached probe (tests)."""
    global _probe
    _probe = _NOT_PROBED
