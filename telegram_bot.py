"""
Secure Telegram control plane for qwen-server.

Provides remote command/control of the local LLM proxy via a Telegram bot.
All commands are auth-gated by Telegram user ID. Admin commands require approval.

Setup:
  1. Create a bot via @BotFather — get TELEGRAM_BOT_TOKEN
  2. Find your user ID via @userinfobot — set TELEGRAM_ALLOWED_USER_IDS
  3. Set TELEGRAM_ADMIN_USER_IDS (subset of ALLOWED, can run mutating commands)
  4. Add both to .env and restart

  Shortcut: for a single-operator setup, set only TELEGRAM_BOT_TOKEN and
  TELEGRAM_CHAT_ID. TELEGRAM_CHAT_ID is used as a fallback for BOTH
  TELEGRAM_ALLOWED_USER_IDS and TELEGRAM_ADMIN_USER_IDS (bot auth) and for
  outbound notifications/approval-gate pushes — so the same ID does not need
  to be repeated under multiple env var names.

Run:
  python telegram_bot.py

Dependencies:
  pip install python-telegram-bot httpx python-dotenv

Command reference:
  READ-ONLY (any allowed user):
    /status          — proxy + ollama + tunnel health
    /models          — loaded Ollama models
    /cost            — local infra cost projection
    /help            — show all commands

  ADMIN-ONLY (immediate):
    /start <svc>     — start ollama|proxy|tunnel|stack
    /stop <svc>      — stop service
    /restart <svc>   — restart service

  ADMIN-ONLY (requires confirmation):
    /agent <task>    — run an agent task (reply 'yes' within 30s to confirm)
    /keylist         — list API key records
    /keycreate <email> <dept> — create new API key

Security model:
  - All messages from non-allowlisted user IDs are silently dropped.
  - Admin commands from non-admin IDs return a permission error.
  - Approval-required commands time out after 30 seconds.
  - The proxy API key used by this bot is stored in TELEGRAM_PROXY_API_KEY.
  - This bot never exposes API keys or secrets in Telegram messages.
  - Rate limiting: max 5 commands per user per minute (in-memory).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

# Before our own imports: packages.config reads the environment when imported.
load_dotenv(Path(__file__).resolve().parent / ".env")

# UNIT 6: import the component-level resolver so /setbrain can derive the
# per-role preset models from the catalog (config/models.yaml) instead of
# keeping a duplicate preset table inline. The catalog is the single source
# of truth — adding a provider to config/models.yaml + the BrainProvider
# Literal makes it /setbrain-eligible with no other change.
from packages.ai.brain_config import (
    all_provider_ids,
    resolve_component_role_models,
)

log = logging.getLogger("qwen-telegram")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] telegram-bot %(message)s",
)

# httpx logs every request at INFO as "HTTP Request: GET <full-url> ...". For
# Telegram that URL carries the bot token in its path (and previously the
# webhook secret in its query), so those INFO lines leak secrets into the
# service logs (rule 6). Quiet httpx to WARNING process-wide — the per-request
# line is noise, and our own code logs what matters. Set here because this
# module is imported by the web process that makes the Telegram calls.
logging.getLogger("httpx").setLevel(logging.WARNING)

# ─── Configuration ─────────────────────────────────────────────────────────────

TELEGRAM_BOT_TOKEN: str = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
# Telegram tokens MUST not contain any whitespace — a common copy-paste error
# from BotFather. Strip all whitespace (not just leading/trailing) defensively.
TELEGRAM_BOT_TOKEN = "".join(TELEGRAM_BOT_TOKEN.split())
PROXY_BASE_URL: str = os.environ.get("PROXY_BASE_URL", "http://localhost:8000").rstrip("/")
PROXY_ADMIN_SECRET: str = os.environ.get("ADMIN_SECRET", "").strip()
PROXY_API_KEY: str = os.environ.get("TELEGRAM_PROXY_API_KEY", "").strip()
# Base URL of the FastAPI backend (login/dashboard/agency app — port 8001 in dev),
# where the un-gated read endpoints /api/autonomy/status and /api/loops live. The
# proxy (PROXY_BASE_URL, port 8000) does NOT carry these. Defaults to PUBLIC_URL
# (the dashboard URL, which routes /api/* to the backend via the Cloudflare worker)
# then falls back to PROXY_BASE_URL so a single-service dev setup still works.
BACKEND_BASE_URL: str = (
    os.environ.get("BACKEND_BASE_URL")
    or os.environ.get("PUBLIC_URL")
    or PROXY_BASE_URL
).rstrip("/")

_raw_allowed = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "").strip()
_raw_admins = os.environ.get("TELEGRAM_ADMIN_USER_IDS", "").strip()
_raw_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()


def _parse_user_ids(raw: str) -> set[int]:
    """Extract numeric Telegram user IDs from a raw env value, tolerantly.

    Accepts comma/space/semicolon separators and ignores wrapping quotes,
    brackets, or stray characters (e.g. ``"123, 456"``, ``[123 456]``,
    ``@name`` is dropped — usernames are not valid IDs). Splits on separators,
    strips wrapping quotes/brackets, and validates each token is purely numeric.
    """
    import re as _re
    if not raw:
        return set()
    # Split on common separators: comma, semicolon, whitespace
    tokens = _re.split(r'[,;\s]+', raw.strip())
    result = set()
    for token in tokens:
        if not token:
            continue
        # Strip surrounding quotes, brackets, parentheses
        cleaned = token.strip().strip('"\'[](){}')
        # Only accept tokens that are purely numeric (with optional leading minus)
        if _re.match(r'^-?\d+$', cleaned):
            result.add(int(cleaned))
        elif cleaned:
            log.debug(
                "Rejected Telegram user ID token %r (cleaned as %r) — must be purely numeric.",
                token, cleaned,
            )
    return result


def _resolve_bot_user_ids(raw_allowed: str, raw_admin: str, raw_chat_id: str) -> tuple[set[int], set[int]]:
    """Resolve the ALLOWED/ADMIN Telegram user-ID sets.

    ``TELEGRAM_CHAT_ID`` is the single-var convention (Autonomy Charter G1):
    when ``TELEGRAM_ALLOWED_USER_IDS`` / ``TELEGRAM_ADMIN_USER_IDS`` are unset,
    the same chat/user ID drives bot auth (allowed + admin) AND notification
    delivery, so operators do not need to set the same ID under multiple env
    var names.
    """
    chat_ids = _parse_user_ids(raw_chat_id)
    allowed = _parse_user_ids(raw_allowed) or chat_ids
    admin = _parse_user_ids(raw_admin) or chat_ids
    return allowed, admin


ALLOWED_USER_IDS: set[int]
ADMIN_USER_IDS: set[int]
ALLOWED_USER_IDS, ADMIN_USER_IDS = _resolve_bot_user_ids(_raw_allowed, _raw_admins, _raw_chat_id)

APPROVAL_TIMEOUT_SECONDS = 30
MAX_COMMANDS_PER_MINUTE = 5

# In-memory pending approvals: user_id → {expires, action, payload}
_pending_approvals: dict[int, dict] = {}
# In-memory rate limiter: user_id → [timestamps]
_rate_buckets: dict[int, list[float]] = defaultdict(list)
# In-memory FreeBuff session state: user_id → {task, models, model}
_freebuff_state: dict[int, dict] = {}

# Strong references to fire-and-forget background tasks (e.g. the approval-gate
# resume). Without this, asyncio may garbage-collect a running task mid-flight
# (Ruff RUF006). Tasks remove themselves on completion.
_bg_tasks: set[asyncio.Task] = set()

# One-shot throttle flag for the silent-drop remediation WARNING. Set to True
# the first time a tele-driven message arrives while ALLOWED_USER_IDS is empty;
# subsequent drops downgrade to INFO so a curious operator pushing the bot
# repeatedly doesn't fill the log with the same line. The flag lives at
# module scope so the check-set is atomic across the bot's single asyncio
# event loop (no awaits between the check and the set). It is NOT reset on
# config reload — that's acceptable because a process restart clears it.
_EMPTY_ALLOWLIST_WARNED: bool = False

# Wall-clock time (epoch seconds) of the last SUCCESSFUL getUpdates poll. This
# is the one signal that distinguishes "the poller is alive and consuming
# updates" from "cards are sent but taps do nothing" — a card is delivered by
# an independent direct sendMessage (NotificationDispatcher / pr_approval_gate)
# and never touches this loop, so a button can look dead while notifications
# still arrive. ``None`` means run_bot has never completed a poll in this
# process (never started, poller disabled here, or wedged on a 409 webhook
# conflict). Read via ``poller_heartbeat_age_sec()`` from the diag endpoint.
_LAST_SUCCESSFUL_POLL_TS: float | None = None


def poller_heartbeat_age_sec() -> float | None:
    """Seconds since the last successful getUpdates poll, or None if never.

    A small value means the long-poll consumer is running in THIS process; a
    large/growing value or None means it is not — which is exactly when inline
    Approve/Reject/merge buttons appear to do nothing.
    """
    if _LAST_SUCCESSFUL_POLL_TS is None:
        return None
    return max(0.0, time.time() - _LAST_SUCCESSFUL_POLL_TS)


# ─── Auth helpers ──────────────────────────────────────────────────────────────

def _is_allowed(user_id: int) -> bool:
    return user_id in ALLOWED_USER_IDS or user_id in ADMIN_USER_IDS


def _is_admin(user_id: int) -> bool:
    return user_id in ADMIN_USER_IDS


def _log_silent_drop(user_id: int) -> None:
    global _EMPTY_ALLOWLIST_WARNED
    """Log a single non-allowlisted telegram drop, with one-shot remediation hint.

    When ``ALLOWED_USER_IDS`` is empty (the operator's "did not trigger
    any responses" bootstrap symptom), fire a WARNING with a remediation
    hint ONCE per process. Subsequent drops downgrade to INFO so the log
    doesn't flood. The non-empty case keeps the original single-line
    WARNING per drop.

    Module-scope ``_EMPTY_ALLOWLIST_WARNED`` flag is read+written here so
    ``_process_update`` (the caller) does not need a ``global``. The flag
    stays TRUE until process restart — acceptable in practice.
    """
    if not ALLOWED_USER_IDS:
        if not _EMPTY_ALLOWLIST_WARNED:
            log.warning(
                "Ignored telegram message from user=%d (allowlist EMPTY — "
                "set TELEGRAM_CHAT_ID or TELEGRAM_ALLOWED_USER_IDS to your "
                "numeric Telegram user ID from @userinfobot, then restart)",
                user_id,
            )
            _EMPTY_ALLOWLIST_WARNED = True
        else:
            log.info(
                "Ignored telegram message from user=%d (allowlist empty — see prior WARNING)",
                user_id,
            )
    else:
        log.warning("Ignored message from non-allowlisted user %d", user_id)


def _poller_disabled() -> bool:
    """True when TELEGRAM_POLLER_DISABLED is set to a truthy value.

    Centralised so the /diag handler and the run_bot() long-poll can never
    drift apart on what counts as truthy. Accepts ``1``, ``true``, ``yes``,
    ``on`` (case-insensitive); any other value (including unset) is False.
    """
    return (
        os.environ.get("TELEGRAM_POLLER_DISABLED", "").strip().lower()
        in ("1", "true", "yes", "on")
    )


# ─── Webhook mode ───────────────────────────────────────────────────────────────
#
# On a Render web service the getUpdates long-poll consumer is a background task
# that can silently stop (poller disabled to avoid a 409 with a worker that isn't
# actually up, a wedged 409, a crashed task), and when it does, cards are still
# delivered by independent direct sendMessage calls while every inline button
# goes dead. A webhook removes that failure mode: Telegram POSTs each update to
# an HTTP endpoint the web service already knows how to serve, so tap handling no
# longer depends on a long-lived poll loop. Webhook and getUpdates are mutually
# exclusive at Telegram (a set webhook makes getUpdates 409), so the poller must
# NOT run when webhook mode is enabled — see backend/server.py startup wiring.


# One-shot throttle for the "webhook requested but cannot be registered" WARNING.
# Mirrors _EMPTY_ALLOWLIST_WARNED: exactly ONE line per process so a request-time
# check (webhook_mode_enabled is called per update) cannot flood the log.
_WEBHOOK_FALLBACK_WARNED: bool = False


def _webhook_public_base_url() -> str:
    """The externally reachable base URL Telegram must POST updates to.

    Render injects ``RENDER_EXTERNAL_URL`` for web services; ``PUBLIC_URL`` is
    the hand-set equivalent (and what local/other platforms use). Empty/whitespace
    means there is no way to hand Telegram a URL, so webhook mode must not run.
    """
    return (
        os.environ.get("RENDER_EXTERNAL_URL", "").strip()
        or os.environ.get("PUBLIC_URL", "").strip()
    ).rstrip("/")


def _warn_webhook_degraded_once(reason: str) -> None:
    """Emit ONE WARNING per process explaining why webhook mode was disabled."""
    global _WEBHOOK_FALLBACK_WARNED
    if _WEBHOOK_FALLBACK_WARNED:
        return
    _WEBHOOK_FALLBACK_WARNED = True
    log.warning(
        "TELEGRAM_WEBHOOK_ENABLED is set but the webhook is DISABLED — %s. "
        "Falling back to long-polling (getUpdates); set RENDER_EXTERNAL_URL "
        "(Render) or PUBLIC_URL to a public HTTPS base URL to enable webhook mode.",
        reason,
    )


def webhook_mode_enabled() -> bool:
    """True when TELEGRAM_WEBHOOK_ENABLED is truthy AND it can actually work.

    Degrades safely instead of aborting: two conditions must hold for webhook
    mode — a shared secret (the webhook endpoint triggers admin actions
    approve/merge, so without one it would be an unauthenticated trigger) and a
    public base URL for Telegram to POST to. Either missing => mode off, the
    poller stays the transport, and a single WARNING per process names the reason.
    """
    enabled = os.environ.get("TELEGRAM_WEBHOOK_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")
    if not enabled:
        return False
    if not webhook_secret():
        _warn_webhook_degraded_once("TELEGRAM_WEBHOOK_SECRET is unset or invalid")
        return False
    if not _webhook_public_base_url():
        _warn_webhook_degraded_once("RENDER_EXTERNAL_URL is empty/whitespace")
        return False
    return True


def webhook_secret() -> str | None:
    """The shared secret Telegram echoes in X-Telegram-Bot-Api-Secret-Token.

    Must be 1–256 chars of A-Z a-z 0-9 _ - (Telegram's own constraint). Returns
    None when unset or invalid so callers fail closed.
    """
    raw = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if not raw or len(raw) > 256:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]+", raw):
        return None
    return raw


def ensure_config_loaded() -> None:
    """Re-resolve the token + allowlists from the environment (idempotent).

    ``run_bot`` does this at startup; webhook mode may dispatch updates without
    ``run_bot`` ever running, so the webhook path calls this first to guarantee
    ALLOWED/ADMIN and the token reflect the environment regardless of import
    order.
    """
    global ALLOWED_USER_IDS, ADMIN_USER_IDS, TELEGRAM_BOT_TOKEN
    if not TELEGRAM_BOT_TOKEN:
        TELEGRAM_BOT_TOKEN = "".join(os.environ.get("TELEGRAM_BOT_TOKEN", "").strip().split())
    ALLOWED_USER_IDS, ADMIN_USER_IDS = _resolve_bot_user_ids(
        os.environ.get("TELEGRAM_ALLOWED_USER_IDS", ""),
        os.environ.get("TELEGRAM_ADMIN_USER_IDS", ""),
        os.environ.get("TELEGRAM_CHAT_ID", ""),
    )


async def process_webhook_update(update: dict) -> None:
    """Dispatch a single Telegram update delivered via webhook.

    Routes to the SAME handlers the long-poll loop uses, so webhook and polling
    behave identically. Best-effort: never raises (a raised error would make
    Telegram retry the delivery in a storm).
    """
    ensure_config_loaded()
    try:
        if update.get("callback_query"):
            await _process_callback(TELEGRAM_BOT_TOKEN, update["callback_query"])
        else:
            await _process_update(TELEGRAM_BOT_TOKEN, update)
    except Exception as exc:  # noqa: BLE001 — one bad update must not break the endpoint
        log.exception("process_webhook_update failed: %s", exc)


async def register_webhook(base_url: str, *, attempts: int = 5) -> dict[str, Any]:
    """Point Telegram at ``<base_url>/api/telegram/webhook``, with retries.

    Sets the secret token and restricts delivery to messages + callback queries
    (the only updates this bot acts on). Called at startup when webhook mode is
    enabled; returns Telegram's parsed response so the caller can log it.

    ``setWebhook`` is validated by Telegram at registration time — it resolves
    the host and probes it — so a cold start races the service becoming
    DNS-resolvable and reachable, and Telegram's own resolver hiccups
    ("Failed to resolve host: Temporary failure in name resolution",
    "Bad Gateway", 429). Those are transient, and setWebhook is idempotent, so
    retry with exponential backoff (2s, 4s, 8s, 16s, capped) before giving up.
    Runs in a startup background task, so the sleeps never block the port
    opening. Returns the last response; the caller falls back to the poller when
    it is still not ``ok``.
    """
    secret = webhook_secret()
    if not secret:
        return {"ok": False, "description": "TELEGRAM_WEBHOOK_SECRET not set/invalid"}
    url = f"{base_url.rstrip('/')}/api/telegram/webhook"
    # POST the params in the request BODY, not the query string: the secret_token
    # must never appear in a URL (URLs get logged/proxied/retained). The bot
    # token is still in the request path, but httpx request logging is quieted to
    # WARNING at import so that line is not emitted either.
    payload = {
        "url": url,
        "secret_token": secret,
        "allowed_updates": ["message", "callback_query"],
        "max_connections": 20,
    }
    result: dict[str, Any] = {"ok": False, "description": "not attempted"}
    for attempt in range(1, max(1, attempts) + 1):
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                r = await client.post(
                    f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setWebhook",
                    json=payload,
                )
            result = r.json()
        except Exception as exc:  # noqa: BLE001 — best-effort; startup must not crash
            result = {"ok": False, "description": f"setWebhook request failed: {exc}"}
        if result.get("ok"):
            return result
        if attempt < attempts:
            backoff = min(2 ** attempt, 16)
            log.warning(
                "setWebhook attempt %d/%d failed (%s) — retrying in %ds",
                attempt, attempts, result.get("description"), backoff,
            )
            await asyncio.sleep(backoff)
    return result


def _check_rate_limit(user_id: int) -> bool:
    now = time.time()
    bucket = _rate_buckets[user_id]
    _rate_buckets[user_id] = [t for t in bucket if now - t < 60]
    if len(_rate_buckets[user_id]) >= MAX_COMMANDS_PER_MINUTE:
        return False
    _rate_buckets[user_id].append(now)
    return True


# ─── Proxy API calls ───────────────────────────────────────────────────────────

def _admin_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {PROXY_ADMIN_SECRET}"}


def _api_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {PROXY_API_KEY}"}


async def _proxy_get(path: str, use_admin: bool = True) -> dict:
    headers = _admin_headers() if use_admin else _api_headers()
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(f"{PROXY_BASE_URL}{path}", headers=headers)
        r.raise_for_status()
        return r.json()


async def _proxy_post(path: str, body: dict, use_admin: bool = True) -> dict:
    headers = _admin_headers() if use_admin else _api_headers()
    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.post(f"{PROXY_BASE_URL}{path}", json=body, headers=headers)
        r.raise_for_status()
        return r.json()


# ─── Command handlers ──────────────────────────────────────────────────────────

async def cmd_status(user_id: int) -> str:
    try:
        data = await _proxy_get("/admin/api/status")
        services = data.get("services", {})
        tunnel_url = data.get("tunnel_url", "unknown")
        lines = ["*Service status:*"]
        for svc, info in services.items():
            state = "running" if info.get("running") else "stopped"
            icon = "🟢" if info.get("running") else "🔴"
            lines.append(f"  {icon} {svc}: {state}")
        lines.append(f"\nTunnel: `{tunnel_url}`")
        return "\n".join(lines)
    except Exception as exc:
        return f"Status check failed: {exc}"


async def cmd_models(user_id: int) -> str:
    try:
        data = await _proxy_get("/health", use_admin=False)
        models = data.get("models", [])
        if not models:
            return "No models loaded."
        return "*Loaded models:*\n" + "\n".join(f"  • `{m}`" for m in models)
    except Exception as exc:
        return f"Model check failed: {exc}"


async def cmd_cost(user_id: int) -> str:
    try:
        from infra_cost import project_session_cost
        proj = project_session_cost()
        return f"*Local infra cost estimate:*\n```\n{proj.summary()}\n```"
    except Exception as exc:
        return f"Cost model error: {exc}"


async def _backend_get(path: str) -> dict:
    """GET an un-gated backend read endpoint (/api/autonomy/status, /api/loops).

    These live on the FastAPI backend, not the proxy, and require no auth — so
    no Authorization header is sent. Never raises a bare httpx error to callers;
    the command handlers wrap this in try/except and surface a friendly message.
    """
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.get(f"{BACKEND_BASE_URL}{path}")
        r.raise_for_status()
        return r.json()


def _grade_icon(grade: str) -> str:
    return {"A": "🟢", "B": "🟢", "C": "🟡", "D": "🟠", "F": "🔴"}.get(grade, "⚪")


async def cmd_autonomy(user_id: int) -> str:
    """Snapshot of the agency's autonomy: active brain, loop readiness, dispatch."""
    try:
        data = await _backend_get("/api/autonomy/status")
    except Exception as exc:
        return f"Autonomy status unavailable: {exc}\n(Is BACKEND_BASE_URL set to the dashboard URL?)"
    brain = data.get("brain") or {}
    brain_provider = brain.get("provider") or brain.get("primary_provider") or "unknown"
    brain_model = brain.get("model") or brain.get("planner_model") or "—"
    lr = data.get("loop_readiness") or {}
    lines = ["*🧠 Agency autonomy*"]
    lines.append(f"Brain: `{brain_provider}` · `{brain_model}`")
    if lr:
        lines.append(
            f"Loops: {_grade_icon(lr.get('grade',''))} {lr.get('score','?')}/100 "
            f"(grade {lr.get('grade','?')}), {lr.get('total_loops','?')} loops, "
            f"drift {'ok' if lr.get('drift_ok') else '⚠'}"
        )
    dispatch = data.get("dispatch") or {}
    if dispatch:
        lines.append(f"Dispatch: `{dispatch.get('status', dispatch.get('last_status','—'))}`")
    missing = data.get("missing_secrets") or []
    if missing:
        lines.append(f"⚠ Missing secrets: {', '.join(missing[:6])}")
    return "\n".join(lines)


async def cmd_loops(user_id: int) -> str:
    """Loop Engineering fleet readiness + the costliest loops, from /api/loops."""
    try:
        data = await _backend_get("/api/loops")
    except Exception as exc:
        return f"Loop fleet unavailable: {exc}\n(Is BACKEND_BASE_URL set to the dashboard URL?)"
    if not data.get("ok"):
        return f"Loop registry error: {data.get('error', 'unknown')}"
    r = data.get("readiness") or {}
    drift = data.get("drift") or {}
    loops = data.get("loops") or []
    lines = [
        f"*🔁 Loop Engineering* {_grade_icon(r.get('grade',''))} "
        f"{r.get('score','?')}/100 (grade {r.get('grade','?')})",
        f"{r.get('total_loops', len(loops))} loops · "
        f"self-heal {round((r.get('self_heal_coverage',0) or 0)*100)}% · "
        f"drift {'✓ ok' if drift.get('ok') else '⚠ drift'}",
    ]
    by_level = r.get("by_level") or {}
    if by_level:
        lines.append("Levels: " + ", ".join(f"{k}={v}" for k, v in by_level.items()))
    # Top 5 loops by monthly token cost — where the spend concentrates.
    ranked = sorted(loops, key=lambda l: l.get("est_monthly_tokens", 0), reverse=True)[:5]
    if ranked:
        lines.append("\n*Costliest loops:*")
        for l in ranked:
            heal = "🩹" if l.get("self_heal") else "  "
            lines.append(f"  {heal} `{l.get('name','?')}` · {l.get('cadence','?')} · {l.get('cost','?')}")
    for note in (r.get("notes") or [])[:3]:
        lines.append(f"⚠ {note}")
    return "\n".join(lines)


async def cmd_control(user_id: int, action: str, target: str) -> str:
    if not _is_admin(user_id):
        return "Permission denied. Admin only."
    valid_actions = {"start", "stop", "restart"}
    valid_targets = {"ollama", "proxy", "tunnel", "stack"}
    if action not in valid_actions or target not in valid_targets:
        return f"Invalid action/target. Use: {valid_actions} / {valid_targets}"
    try:
        data = await _proxy_post("/admin/api/control", {"action": action, "target": target})
        return f"{action} {target}: `{data.get('status', 'ok')}`"
    except Exception as exc:
        return f"Control failed: {exc}"


# ── N5: mutating Telegram control (service-token-gated) ─────────────────────
# Roadmap item N5: /setbrain + /merge let the operator mutate the brain config
# and merge an approved PR from the phone. Both call backend endpoints gated
# by the X-Service-Token header (services.service_token). The service token
# comes from the SERVICE_TOKEN env var on the bot side — different from the
# PROXY_ADMIN_SECRET used by /control because /setbrain + /merge mutate the
# brain config + master branch (higher-stakes than service control).

SERVICE_TOKEN: str = os.environ.get("SERVICE_TOKEN", "").strip()


def _service_token_headers() -> dict[str, str]:
    """Headers for service-token-gated mutating endpoints (N5)."""
    h: dict[str, str] = {}
    if SERVICE_TOKEN:
        h["X-Service-Token"] = SERVICE_TOKEN
    return h


async def cmd_setbrain(user_id: int, provider: str) -> str:
    """/setbrain <provider> — switch the active brain from the phone (N5).

    Provider must be one of the catalog providers (UNIT 6: all 15 providers
    in ``config/models.yaml`` are now eligible — was previously limited to
    a hardcoded 4-element set). Calls ``PATCH /admin/api/policy/brain`` with
    the provider's preset model ids (resolved from the catalog via
    ``resolve_component_role_models``); the backend's liveness-probe guard
    refuses to persist a dead model.
    """
    if not _is_admin(user_id):
        return "Permission denied. Admin only."
    provider = (provider or "").lower().strip()
    # UNIT 6: derive the valid set from the catalog (BrainProvider Literal)
    # so adding a provider makes it /setbrain-eligible with no other change.
    valid = set(all_provider_ids())
    if provider not in valid:
        return f"Invalid provider. Use one of: {sorted(valid)}"

    if not SERVICE_TOKEN:
        return (
            "Service token not configured on the bot — set SERVICE_TOKEN to "
            "enable /setbrain (the backend must also have it set)."
        )

    # UNIT 6: resolve the per-role preset models from the catalog (single
    # source of truth) instead of keeping a duplicate preset table inline.
    # The resolver honours a saved DB brain config when the provider matches
    # the active primary; otherwise it returns the catalog preset.
    role_models = resolve_component_role_models(
        component="telegram_bot",
        provider=provider,
    )
    patch = {
        "primary_provider": provider,
        "planner_model":  role_models["planner"],
        "executor_model": role_models["executor"],
        "verifier_model": role_models["verifier"],
        "judge_model":    role_models["judge"],
    }

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            r = await client.patch(
                f"{PROXY_BASE_URL}/admin/api/policy/brain",
                json=patch,
                headers=_service_token_headers(),
            )
            if r.status_code == 503:
                return (
                    "Service token not configured on the backend — "
                    "set SERVICE_TOKEN to enable /setbrain."
                )
            if r.status_code == 401:
                return "Service token rejected — check SERVICE_TOKEN matches the backend."
            if r.status_code == 422:
                # Liveness probe failed — never land on a dead model.
                detail = r.json().get("detail", {})
                failures = detail.get("failures", []) if isinstance(detail, dict) else []
                if failures:
                    names = [f"{f.get('role')}={f.get('model')}" for f in failures[:3]]
                    return f"❌ Refusing to switch — liveness probe failed: {names}"
                return f"❌ Refusing to switch — {detail}"
            r.raise_for_status()
            data = r.json()
        cfg = data.get("config", {})
        return (
            f"✅ Brain switched to *{provider}* (actor=`service:telegram`)\n"
            f"  planner:  `{cfg.get('planner_model')}`\n"
            f"  executor: `{cfg.get('executor_model')}`\n"
            f"  verifier: `{cfg.get('verifier_model')}`\n"
            f"  judge:    `{cfg.get('judge_model')}`"
        )
    except Exception as exc:
        return f"/setbrain failed: {exc}"


async def cmd_merge(user_id: int, pr_number_str: str) -> str:
    """/merge <pr> — merge an approved PR from the phone (N5).

    The backend refuses to merge a draft, a PR with failing CI, or a PR
    whose head SHA doesn't match ``expected_sha``. We don't send
    ``expected_sha`` from the bot (the operator is reacting to a Telegram
    notification showing the SHA, not pasting it) — the backend's CI-green
    + mergeable_state guards are sufficient.
    """
    if not _is_admin(user_id):
        return "Permission denied. Admin only."

    if not SERVICE_TOKEN:
        return (
            "Service token not configured on the bot — set SERVICE_TOKEN to "
            "enable /merge (the backend must also have it set)."
        )

    try:
        pr_number = int(pr_number_str)
    except (TypeError, ValueError):
        return "Usage: /merge <pr-number> (e.g. /merge 855)"

    if pr_number <= 0:
        return "PR number must be a positive integer."

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            r = await client.post(
                f"{PROXY_BASE_URL}/admin/api/prs/{pr_number}/merge",
                json={"merge_method": "squash"},
                headers=_service_token_headers(),
            )
            if r.status_code == 503:
                return (
                    "Service token not configured on the backend — "
                    "set SERVICE_TOKEN to enable /merge."
                )
            if r.status_code == 401:
                return "Service token rejected — check SERVICE_TOKEN matches the backend."
            if r.status_code == 422:
                detail = r.json().get("detail", "")
                return f"❌ Refusing to merge PR #{pr_number}: {detail}"
            if r.status_code == 404:
                return f"❌ PR #{pr_number} not found."
            r.raise_for_status()
            data = r.json()
        merge_sha = (data.get("merge_sha") or "")[:8]
        return (
            f"✅ Merged PR #{pr_number} via squash "
            f"(sha=`{merge_sha}`, actor=`service:telegram`)"
        )
    except Exception as exc:
        return f"/merge failed: {exc}"


async def _process_pr_callback(
    bot_token: str,
    callback_id: str,
    chat_id: int,
    message_id: int,
    action: str,
    arg: str | None,
) -> None:
    """Handle the green-PR approval card buttons (pr_merge / pr_reject).

    ``pr_merge`` enables GitHub auto-merge via the service-token-gated backend
    endpoint (the PR lands when checks pass, rebasing if behind); ``pr_reject``
    dismisses the card without touching the PR. The caller (``_process_callback``)
    has already enforced admin-only, so no re-check here.
    """
    try:
        pr_number = int(arg or "")
    except (TypeError, ValueError):
        await _answer_callback(bot_token, callback_id, "Bad PR number.")
        return

    if action == "pr_reject":
        await _answer_callback(bot_token, callback_id, "Dismissed.")
        await _edit_message(bot_token, chat_id, message_id, f"❌ PR #{pr_number} approval dismissed.")
        return

    if action != "pr_merge":
        await _answer_callback(bot_token, callback_id)
        return

    if not SERVICE_TOKEN:
        await _answer_callback(bot_token, callback_id, "SERVICE_TOKEN not set.")
        return

    await _answer_callback(bot_token, callback_id, "Enabling auto-merge…")
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            r = await client.post(
                f"{PROXY_BASE_URL}/admin/api/prs/{pr_number}/merge",
                json={"auto_merge": True, "merge_method": "squash"},
                headers=_service_token_headers(),
            )
        if r.status_code in (401, 503):
            await _edit_message(bot_token, chat_id, message_id,
                                f"❌ PR #{pr_number}: service token not accepted by the backend.")
            return
        if r.status_code == 404:
            await _edit_message(bot_token, chat_id, message_id, f"❌ PR #{pr_number} not found.")
            return
        if r.status_code == 422:
            detail = r.json().get("detail", "")
            await _edit_message(bot_token, chat_id, message_id,
                                f"❌ PR #{pr_number}: {detail}")
            return
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        await _edit_message(bot_token, chat_id, message_id, f"PR #{pr_number} merge failed: {exc}")
        return

    if data.get("status") == "auto_merge_enabled":
        await _edit_message(bot_token, chat_id, message_id,
                            f"✅ Auto-merge enabled for PR #{pr_number} (squash) — "
                            "it will land when checks pass.")
    else:
        merge_sha = (data.get("merge_sha") or data.get("sha") or "")[:8]
        await _edit_message(bot_token, chat_id, message_id,
                            f"✅ Merged PR #{pr_number} (sha=`{merge_sha}`, actor=`service:telegram`)")


async def cmd_keylist(user_id: int) -> str:
    if not _is_admin(user_id):
        return "Permission denied. Admin only."
    try:
        data = await _proxy_get("/admin/api/users")
        records = data.get("records", [])
        if not records:
            return "No keys found."
        lines = [f"*API Keys ({len(records)}):*"]
        for rec in records[:10]:
            lines.append(f"  • `{rec['key_id']}` — {rec['email']} ({rec['department']})")
        if len(records) > 10:
            lines.append(f"  …and {len(records) - 10} more")
        return "\n".join(lines)
    except Exception as exc:
        return f"Key list failed: {exc}"


def _request_approval(user_id: int, action: str, payload: dict) -> None:
    _pending_approvals[user_id] = {
        "expires": time.time() + APPROVAL_TIMEOUT_SECONDS,
        "action": action,
        "payload": payload,
    }


def _pop_approval(user_id: int) -> dict | None:
    pending = _pending_approvals.get(user_id)
    if not pending:
        return None
    if time.time() > pending["expires"]:
        del _pending_approvals[user_id]
        return None
    del _pending_approvals[user_id]
    return pending


# ─── Telegram update processing ────────────────────────────────────────────────

async def _send_message(bot_token: str, chat_id: int, text: str, parse_mode: str = "Markdown") -> Optional[int]:
    """Send a plaintext Markdown-v1 message and return its Telegram message_id.

    Returns ``None`` when the bot's response parsing fails (no message_id in
    payload, network error, OR Telegram rejected with a 4xx). Existing call
    sites assign the result to ``None`` so adding a return type doesn't break
    them. The new inbound-router callers use ``_send_message_with_id`` (an
    alias below) so it's obvious the bot_message_links linkage depends on the
    message_id being returned.
    """
    return await _send_message_with_id(bot_token, chat_id, text, parse_mode=parse_mode)


async def _send_message_with_id(
    bot_token: str,
    chat_id: int,
    text: str,
    parse_mode: str = "Markdown",
) -> Optional[int]:
    """Send a message and return the Telegram ``message_id``.

    Used by ``telegram_inbound_handlers`` so ``bot_message_links.link_message``
    can capture the outbound ID. Never raises — the webhook must not 5xx on
    a transient Telegram API error.
    """
    payload = {"chat_id": chat_id, "text": text, "parse_mode": parse_mode}
    try:
        from packages.runs import notify_telegram

        if notify_telegram.in_run():  # inside a run step: sent at most once per step
            r = await notify_telegram.post_once(bot_token, chat_id, payload, timeout=10.0)
            if r is None:
                return None
        else:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.post(
                    f"https://api.telegram.org/bot{bot_token}/sendMessage",
                    json=payload,
                )
        if r.status_code != 200:
            log.warning(
                "_send_message_with_id non-200 chat_id=%s status=%s",
                chat_id, r.status_code,
            )
            return None
        try:
            body = r.json()
        except Exception as exc:  # pragma: no cover - malformed JSON
            log.warning("_send_message_with_id json_decode_failed: %s", exc)
            return None
        return int(((body or {}).get("result") or {}).get("message_id") or 0) or None
    except Exception as exc:  # noqa: BLE001 - any network error -> None
        log.warning("_send_message_with_id failed chat_id=%s exc=%s", chat_id, exc)
        return None


async def _send_keyboard(
    bot_token: str, chat_id: int, text: str, keyboard: list[list[dict]], parse_mode: str = "Markdown"
) -> None:
    """Send a message with an inline keyboard (list of button rows)."""
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": parse_mode,
        "reply_markup": {"inline_keyboard": keyboard},
    }
    from packages.runs import notify_telegram

    if notify_telegram.in_run():  # inside a run step: sent at most once per step
        await notify_telegram.post_once(bot_token, chat_id, payload, timeout=10.0)
        return
    async with httpx.AsyncClient(timeout=10.0) as client:
        await client.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            json=payload,
        )


async def _edit_message(
    bot_token: str,
    chat_id: int,
    message_id: int,
    text: str,
    keyboard: list[list[dict]] | None = None,
    parse_mode: str = "Markdown",
) -> None:
    """Edit an existing message's text and (optionally) its inline keyboard.

    Best-effort: NEVER raises. A 5s timeout protects against a hung Telegram
    API; any failure (timeout, network, 4xx) is logged but swallowed so a
    Telegram-side flake cannot break an end-user-facing callback flow. The
    webhook must not 5xx on a transient Telegram API error.
    """
    payload: dict = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": parse_mode,
    }
    if keyboard is not None:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(
                f"https://api.telegram.org/bot{bot_token}/editMessageText",
                json=payload,
            )
    except Exception as exc:  # noqa: BLE001 - best-effort UX update
        log.warning(
            "_edit_message failed (chat_id=%s message_id=%s): %s",
            chat_id, message_id, exc,
        )


async def _answer_callback(
    bot_token: str, callback_id: str, text: str = "", *, show_alert: bool = False
) -> None:
    """Acknowledge a callback query so Telegram stops the button's loading spinner.

    Best-effort: NEVER raises. Telegram's client UI shows a "loading"
    indicator on the tapped inline button until ``answerCallbackQuery`` is
    received OR the bot stops responding \u2014 letting an exception escape
    this function leaves the spinner up indefinitely. A 5s timeout protects
    against a slow / hostile Telegram API. Errors are logged but swallowed
    so a Telegram outage cannot break an end-user-facing flow.

    ``show_alert=True`` renders ``text`` as a modal the user must dismiss
    instead of the default toast that auto-fades in ~1s. Use it for failures
    (denied / not-found / error) that would otherwise look like the button
    "did nothing" \u2014 a silently-fading toast on an unedited message is
    indistinguishable from a dead button.
    """
    payload: dict[str, Any] = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text
    if show_alert:
        payload["show_alert"] = True
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(
                f"https://api.telegram.org/bot{bot_token}/answerCallbackQuery",
                json=payload,
            )
    except Exception as exc:  # noqa: BLE001 - spinner must clear even on Telegram outage
        log.warning(
            "_answer_callback failed (callback_id=%s): %s",
            callback_id, exc,
        )


# ─── FreeBuff (free-NVIDIA coding agent) ────────────────────────────────────────

def _parse_callback(data: str) -> tuple[str, str | None]:
    """Parse callback_data of the form ``fb:<action>[:<arg>]`` (FreeBuff) or
    ``wfo:<action>:<run_id>`` (workflow-orchestrator approval gate, G1).

    Returns ``(action, arg)``; ``arg`` is None when absent. ``wfo:`` actions
    are returned as ``wfo_<action>`` (e.g. ``wfo_approve``) so callers can
    dispatch on them without colliding with FreeBuff action names. Unknown
    prefixes yield ``("", None)``.
    """
    if not data:
        return "", None
    if data.startswith("fb:"):
        parts = data.split(":", 2)
        action = parts[1] if len(parts) > 1 else ""
        arg = parts[2] if len(parts) > 2 else None
        return action, arg
    if data.startswith("wfo:"):
        parts = data.split(":", 2)
        action = parts[1] if len(parts) > 1 else ""
        arg = parts[2] if len(parts) > 2 else None
        return (f"wfo_{action}" if action else ""), arg
    if data.startswith("task:"):
        parts = data.split(":", 2)
        action = parts[1] if len(parts) > 1 else ""
        arg = parts[2] if len(parts) > 2 else None
        return (f"task_{action}" if action else ""), arg
    return "", None


def _model_keyboard(models: list[str]) -> list[list[dict]]:
    """Build an inline keyboard mapping each free model to ``fb:model:<idx>``.

    Model IDs (e.g. ``meta/llama-3.3-70b-instruct``) can exceed Telegram's
    64-byte callback_data limit, so we send the index and resolve it server-side
    from the per-user stored model list.
    """
    return [[{"text": m, "callback_data": f"fb:model:{i}"}] for i, m in enumerate(models)]


def _review_keyboard() -> list[list[dict]]:
    """Accept / reject keyboard shown after a FreeBuff plan is generated."""
    return [[
        {"text": "✅ Accept & run", "callback_data": "fb:accept"},
        {"text": "❌ Reject", "callback_data": "fb:reject"},
    ]]


# ── FreeBuff backend: embedded (in-process agent) or HTTP (proxy) ───────────────
# Embedded mode runs FreeBuffAgent directly in this process — no proxy server
# needed — so the bot is a single self-contained 24x7 worker (Render/Docker).
# HTTP mode (default) talks to a running proxy at PROXY_BASE_URL.

def _embedded() -> bool:
    return os.environ.get("FREEBUFF_EMBEDDED", "").strip().lower() in {"true", "1", "yes"}


def _freebuff_max_steps() -> int:
    try:
        return max(1, min(20, int(os.environ.get("FREEBUFF_MAX_STEPS", "10"))))
    except ValueError:
        return 10


async def _fb_models() -> list[str]:
    """Return the free model list (embedded or via proxy)."""
    if _embedded():
        from agent.loop import FreeBuffAgent
        return FreeBuffAgent.available_models()
    data = await _proxy_get("/freebuff/models", use_admin=False)
    return data.get("models", [])


async def _fb_plan(task: str, model: str) -> dict:
    """Generate a read-only plan (embedded or via proxy). Shape: {model, plan}."""
    if _embedded():
        from agent.loop import FreeBuffAgent
        agent = FreeBuffAgent(model=model)
        plan = await agent.plan(
            instruction=task, history=[], requested_model=model,
            max_steps=_freebuff_max_steps(),
        )
        return {"model": agent.resolve_model(model), "plan": plan.model_dump()}
    return await _proxy_post(
        "/freebuff/plan", {"instruction": task, "model": model}, use_admin=False,
    )


async def _fb_run(task: str, model: str) -> dict:
    """Execute a FreeBuff task (embedded or via proxy). Shape: {result: {...}}."""
    if _embedded():
        return await _embedded_run(task, model)
    return await _proxy_post(
        "/freebuff/run",
        {"instruction": task, "model": model, "auto_commit": True, "open_pr": True},
        use_admin=False,
    )


async def _embedded_run(task: str, model: str) -> dict:
    """Run FreeBuffAgent in-process against a fresh clone, committing + opening a PR.

    Clones FREEBUFF_REPO_URL with the GitHub token so the agent edits a real
    checkout and its existing auto-push/PR path can open a draft PR. Returns the
    same ``{"result": {...}}`` shape as the proxy endpoint so callers are agnostic.
    """
    import re
    import shutil

    from agent.loop import FreeBuffAgent

    repo_url = os.environ.get("FREEBUFF_REPO_URL", "").strip()
    base_branch = os.environ.get("FREEBUFF_BASE_BRANCH", "master").strip() or "master"
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_PAT")
    workspace_root: str | None = None

    if repo_url and token:
        m = re.search(r"github\.com[:/]([^/]+)/([^/#?.]+)", repo_url)
        if m:
            from agent.github_tools import LocalWorkspace
            owner, repo = m.group(1), m.group(2)
            try:
                ws = LocalWorkspace(owner, repo, token)
                if ws.path.exists():
                    shutil.rmtree(ws.path, ignore_errors=True)
                await ws.clone_or_pull()
                workspace_root = str(ws.path)
            except Exception as exc:  # clone failure → run without PR, still report
                log.warning("FreeBuff clone failed (%s) — running without PR", exc)

    agent = FreeBuffAgent(
        model=model,
        workspace_root=workspace_root,
        github_token=token,
        repo_url=repo_url or None,
        base_branch=base_branch,
    )

    # Allow the agent run even when the host process runs in orchestrator mode
    # (e.g. embedded in the backend web service). FreeBuff is a sanctioned,
    # user-invoked path, so we set the orchestrator bypass for the duration of
    # this run — the same mechanism TaskExecutionCoordinator uses. Harmless when
    # the process is already in legacy mode (dedicated worker).
    bypass_token = None
    try:
        from services.workflow_orchestrator import _BYPASS
        bypass_token = _BYPASS.set(True)
    except Exception:
        _BYPASS = None  # type: ignore[assignment]
    try:
        result = await agent.run(
            instruction=task, history=[], requested_model=model,
            auto_commit=True, max_steps=_freebuff_max_steps(),
        )
    finally:
        if bypass_token is not None and _BYPASS is not None:
            _BYPASS.reset(bypass_token)
    return {"result": result}


async def cmd_freebuff(user_id: int, chat_id: int, bot_token: str, task: str) -> None:
    """Start a FreeBuff flow: fetch free models and present a picker keyboard."""
    if not _is_admin(user_id):
        await _send_message(bot_token, chat_id, "Permission denied. Admin only.")
        return
    if not task:
        await _send_message(bot_token, chat_id, "Usage: /freebuff <task description>")
        return
    try:
        models = await _fb_models()
    except Exception as exc:
        await _send_message(bot_token, chat_id, f"Could not load FreeBuff models: {exc}")
        return
    if not models:
        await _send_message(bot_token, chat_id, "No free models available.")
        return
    _freebuff_state[user_id] = {"task": task, "models": models, "model": None}
    await _send_keyboard(
        bot_token,
        chat_id,
        f"*FreeBuff task:* `{task[:200]}`\n\nPick a free NVIDIA model:",
        _model_keyboard(models),
    )


async def _process_callback(bot_token: str, callback: dict) -> None:
    """Handle an inline-button press for the FreeBuff accept/reject/model flow."""
    callback_id = callback.get("id", "")
    user_id = callback.get("from", {}).get("id", 0)
    message = callback.get("message", {}) or {}
    chat_id = message.get("chat", {}).get("id", 0)
    message_id = message.get("message_id", 0)
    data = callback.get("data", "")

    if not _is_allowed(user_id) or not _is_admin(user_id):
        # This is the ONLY callback path that returns without editing the
        # message, so a plain toast here is what makes a tapped Approve/Reject
        # button look dead ("clicking does nothing"). The common cause is an
        # operator who set TELEGRAM_ALLOWED_USER_IDS but not
        # TELEGRAM_ADMIN_USER_IDS: the approval card is delivered (delivery
        # falls back to the ALLOWED set) yet acting on it needs ADMIN, which
        # does NOT fall back to ALLOWED. Surface it as a modal + a log line
        # naming the fix instead of failing silently.
        log.warning(
            "Rejected callback from user_id=%s — admin-only. ADMIN_USER_IDS=%s. "
            "If this is you, set TELEGRAM_ADMIN_USER_IDS (or TELEGRAM_CHAT_ID) to "
            "your numeric Telegram ID and restart the bot.",
            user_id, ADMIN_USER_IDS or "(empty)",
        )
        await _answer_callback(
            bot_token, callback_id,
            "Not allowed — this action is admin-only. Add your Telegram user ID "
            "to TELEGRAM_ADMIN_USER_IDS (or set TELEGRAM_CHAT_ID) and restart.",
            show_alert=True,
        )
        return

    action, arg = _parse_callback(data)
    if not action:
        await _answer_callback(bot_token, callback_id)
        return

    if action.startswith("wfo_"):
        await _process_wfo_callback(bot_token, callback_id, chat_id, message_id, user_id, action, arg)
        return

    if action.startswith("task_"):
        await _process_task_callback(bot_token, callback_id, chat_id, message_id, action, arg)
        return

    if action.startswith("pr_"):
        await _process_pr_callback(bot_token, callback_id, chat_id, message_id, action, arg)
        return

    state = _freebuff_state.get(user_id)
    if not state:
        await _answer_callback(bot_token, callback_id, "Session expired. Start with /freebuff.")
        return

    if action == "model":
        models = state.get("models", [])
        try:
            model = models[int(arg)]
        except (TypeError, ValueError, IndexError):
            await _answer_callback(bot_token, callback_id, "Invalid model.")
            return
        state["model"] = model
        await _answer_callback(bot_token, callback_id, f"Planning with {model}…")
        await _edit_message(bot_token, chat_id, message_id, f"Generating plan with `{model}`…")
        try:
            result = await _fb_plan(state["task"], model)
            plan = result.get("plan", {})
            steps = plan.get("steps", [])
            lines = [f"*Plan* (`{model}`)", f"_{plan.get('goal', state['task'])[:300]}_", ""]
            for i, step in enumerate(steps[:10], start=1):
                lines.append(f"{i}. {str(step.get('description', ''))[:160]}")
            await _edit_message(bot_token, chat_id, message_id, "\n".join(lines), _review_keyboard())
        except Exception as exc:
            await _edit_message(bot_token, chat_id, message_id, f"Plan failed: {exc}")
        return

    if action == "reject":
        _freebuff_state.pop(user_id, None)
        await _answer_callback(bot_token, callback_id, "Rejected.")
        await _edit_message(bot_token, chat_id, message_id, "❌ FreeBuff task rejected.")
        return

    if action == "accept":
        model = state.get("model")
        if not model:
            await _answer_callback(bot_token, callback_id, "Pick a model first.")
            return
        await _answer_callback(bot_token, callback_id, "Running…")
        await _edit_message(bot_token, chat_id, message_id, f"Running FreeBuff with `{model}`… (this may take a while)")
        try:
            result = await _fb_run(state["task"], model)
            summary = result.get("result", {}).get("summary", str(result))
            pr_url = (result.get("result", {}) or {}).get("pr_url")
            text = f"*FreeBuff result* (`{model}`)\n```\n{summary[:3000]}\n```"
            if pr_url:
                text += f"\n\nPR: {pr_url}"
            await _edit_message(bot_token, chat_id, message_id, text)
        except Exception as exc:
            await _edit_message(bot_token, chat_id, message_id, f"FreeBuff run failed: {exc}")
        finally:
            _freebuff_state.pop(user_id, None)
        return

    await _answer_callback(bot_token, callback_id)


async def _process_task_callback(
    bot_token: str,
    callback_id: str,
    chat_id: int,
    message_id: int,
    action: str,
    task_id: str | None,
) -> None:
    """Handle Approve/Reject inline-button presses for task execution gates.

    Callback data format: ``task:approve:<task_id>:<token>`` / ``task:reject:<task_id>:<token>``.
    The token names the instructions the message showed; a stale one changes nothing.
    Mirrors the ``wfo:`` approval flow but targets the task execution gate in
    ``tasks/service.py`` (TaskWorkflowService.approve_execution / reject).

    Invariant: ``_answer_callback`` is invoked at least once before this
    function returns so Telegram's "loading" spinner always clears. The store
    calls are wrapped in ``asyncio.wait_for`` so a hung datastore (e.g.,
    unreachable Mongo) cannot exceed Telegram's patience window; on timeout
    we answer the callback AND edit the original message to a diagnostic
    view so the operator is not stuck looking at "Loading\u2026".
    ``_answer_callback`` and ``_edit_message`` are themselves best-effort
    (never raise); see tests/test_telegram_task_callback.py for the
    production timing invariants.
    """
    task_id, _, token = (task_id or "").partition(":")
    if not task_id:
        await _answer_callback(bot_token, callback_id, "Missing task ID.")
        return

    try:
        from tasks.approval_notice import awaits_execution_approval, stale_reason
        from tasks.service import TaskExecutionCoordinator, TaskWorkflowService
        from telegram_service import _escape_md_v1

        try:
            workflow = TaskWorkflowService()
        except Exception as exc:
            await _answer_callback(
                bot_token, callback_id,
                f"Storage unavailable: {type(exc).__name__}",
            )
            await _edit_message(
                bot_token, chat_id, message_id,
                f"\u26a0\ufe0f *Cannot approve* \u2014 the bot's task store is not "
                f"reachable (`{type(exc).__name__}: {str(exc)[:120]}`).\n\n"
                f"Configure `STORAGE_BACKEND=sqlite` + `SQLITE_DB_PATH=...` (or "
                f"`MONGO_URL=...`) on the bot service and restart. See "
                f"`docs/configuration-reference.md`.",
            )
            return

        try:
            task = await asyncio.wait_for(workflow.store.get(task_id), timeout=8.0)
        except asyncio.TimeoutError:
            await _answer_callback(bot_token, callback_id, "Storage slow \u2014 try again.")
            await _edit_message(
                bot_token, chat_id, message_id,
                f"\u26a0\ufe0f *Timed out* fetching `{task_id}` from storage (8s). "
                f"Try the button again, or open the dashboard at `PUBLIC_URL`/tasks "
                f"to inspect manually.",
            )
            return
        except Exception as exc:
            await _answer_callback(
                bot_token, callback_id, f"Lookup error: {type(exc).__name__}"
            )
            await _edit_message(
                bot_token, chat_id, message_id,
                f"\u274c *Storage lookup failed* for `{task_id}`: "
                f"`{type(exc).__name__}: {str(exc)[:120]}`.",
            )
            return

        if not task:
            await _answer_callback(bot_token, callback_id, "Task not found.")
            await _edit_message(
                bot_token, chat_id, message_id,
                f"\u26a0\ufe0f *Task not found* \u2014 `{task_id}` is not visible to "
                f"this bot.\n\n"
                f"This usually means the bot's task store is configured against "
                f"a different database than the worker that queued the task "
                f"(`STORAGE_BACKEND` / `SQLITE_DB_PATH` / `MONGO_URL` must match "
                f"between worker and bot). Inspect on the dashboard: "
                f"`PUBLIC_URL`/tasks/{task_id}.",
            )
            return

        if stale := stale_reason(task, token):
            await _answer_callback(bot_token, callback_id, stale)
            await _edit_message(
                bot_token, chat_id, message_id,
                f"\u26a0\ufe0f *Nothing was decided* \u2014 `{task_id}`\n{stale} "
                "Open it on the dashboard to see where it stands.",
            )
            if awaits_execution_approval(task):
                TaskExecutionCoordinator._notify_execution_gate(task)  # the request as it is now
            return

        if action == "task_approve":
            try:
                workflow.approve_execution(
                    task, actor="telegram_bot", approved=True, reason="Approved via Telegram",
                )
                await asyncio.wait_for(workflow.store.update(task), timeout=8.0)
            except asyncio.TimeoutError:
                await _answer_callback(bot_token, callback_id, "Storage slow \u2014 try again.")
                await _edit_message(
                    bot_token, chat_id, message_id,
                    f"\u26a0\ufe0f *Approved in memory but the write timed out* "
                    f"(8s). `{task_id}` is still pending and may double-process \u2014 "
                    f"inspect on the dashboard.",
                )
                log.warning(
                    "_process_task_callback: store.update(%s) timed out in approve path",
                    task_id,
                )
                return
            except Exception as exc:
                await _answer_callback(bot_token, callback_id, f"Approve failed: {exc}")
                await _edit_message(
                    bot_token, chat_id, message_id,
                    f"\u274c *Approve failed* for `{task_id}`: "
                    f"`{type(exc).__name__}: {str(exc)[:120]}`",
                )
                log.warning("_process_task_callback: approve(%s) failed: %s", task_id, exc)
                return
            await _answer_callback(bot_token, callback_id, "Approved \u2705")
            await _edit_message(
                bot_token, chat_id, message_id,
                f"\u2705 *Approved* \u2014 `{task_id}`\n"
                f"{_escape_md_v1((task.title or '')[:120])}\n"
                "The agent will now execute this task. You'll get a follow-up "
                "in this chat when the run completes.",
            )
        elif action == "task_reject":
            try:
                workflow.approve_execution(
                    task, actor="telegram_bot", approved=False, reason="Rejected via Telegram",
                )
                await asyncio.wait_for(workflow.store.update(task), timeout=8.0)
            except asyncio.TimeoutError:
                await _answer_callback(bot_token, callback_id, "Storage slow \u2014 try again.")
                await _edit_message(
                    bot_token, chat_id, message_id,
                    f"\u26a0\ufe0f *Rejected in memory but the write timed out*. "
                    f"`{task_id}` is still pending \u2014 inspect on the dashboard.",
                )
                log.warning(
                    "_process_task_callback: store.update(%s) timed out in reject path",
                    task_id,
                )
                return
            except Exception as exc:
                await _answer_callback(bot_token, callback_id, f"Reject failed: {exc}")
                await _edit_message(
                    bot_token, chat_id, message_id,
                    f"\u274c *Reject failed* for `{task_id}`: "
                    f"`{type(exc).__name__}: {str(exc)[:120]}`",
                )
                log.warning("_process_task_callback: reject(%s) failed: %s", task_id, exc)
                return
            await _answer_callback(bot_token, callback_id, "Rejected \u274c")
            await _edit_message(
                bot_token, chat_id, message_id,
                f"\u274c *Rejected* \u2014 `{task_id}`\n"
                f"{_escape_md_v1((task.title or '')[:120])}",
            )
        else:
            await _answer_callback(bot_token, callback_id, "Unknown action.")
    except Exception as exc:
        # Defense-in-depth: even if our inner handler raised something we
        # did not anticipate, make sure Telegram's spinner clears.
        # _answer_callback is best-effort (swallows exceptions), so a
        # Telegram API outage on this follow-up call still leaves a clean
        # log line for an operator to act on.
        log.exception("task callback crashed for %s: %s", task_id, exc)
        await _answer_callback(bot_token, callback_id, "Internal error \u2014 try again.")


class _WfoMessageState:
    """Edit ordering for one approval message: the latest tap, a lock, and the taps in flight."""

    __slots__ = ("latest", "lock", "refs")

    def __init__(self) -> None:
        self.latest: object | None = None
        self.lock = asyncio.Lock()
        self.refs = 0


# Keyed by (chat_id, message_id); an entry lives while any tap on that message is in flight.
_wfo_messages: dict[tuple[int, int], _WfoMessageState] = {}


def _begin_wfo_attempt(key: tuple[int, int], attempt: object) -> _WfoMessageState:
    """Register *attempt* as the latest tap on the message; pair with ``_end_wfo_attempt``."""
    state = _wfo_messages.setdefault(key, _WfoMessageState())
    state.latest = attempt
    state.refs += 1
    return state


def _end_wfo_attempt(key: tuple[int, int], state: _WfoMessageState) -> None:
    """Release one tap; the message's entry goes once no tap on it is in flight."""
    state.refs -= 1
    if state.refs <= 0 and _wfo_messages.get(key) is state:
        del _wfo_messages[key]


async def _wait_for_ack(acked: asyncio.Event) -> None:
    """Wait until the handler's optimistic Telegram update is done.

    No timeout: the handler sets *acked* in a ``finally``, and giving up early would let the
    correction land before the optimistic "Approved" edit, which would then hide it.
    """
    await acked.wait()


def _wfo_gate_keyboard(run_id: str) -> list[list[dict]]:
    """The Approve/Reject buttons of a workflow approval message."""
    return [[
        {"text": "✅ Approve", "callback_data": f"wfo:approve:{run_id}"},
        {"text": "❌ Reject", "callback_data": f"wfo:reject:{run_id}"},
    ]]


async def _reject_wfo_run(
    orchestrator: Any,
    run_id: str,
    rejected_by: str,
    callback_id: str,
    message: tuple[str, int, int],
) -> None:
    """Reject a run waiting at the approval gate and say in the message what happened."""
    from services.workflow_run_guards import RejectionNotPersisted

    bot_token, chat_id, message_id = message
    keyboard = None
    try:
        await orchestrator.reject(run_id, rejected_by=rejected_by)
    except KeyError:
        answer = "Run not found."
        text = f"⚠️ Run `{run_id}` not found — it may have already been resolved."
    except ValueError as exc:
        answer, text = "Already resolved.", f"ℹ️ Run `{run_id}` is {exc}, so nothing was rejected."
    except RejectionNotPersisted:
        answer = "Not saved. Try again shortly."
        text = (f"⚠️ Rejection of run `{run_id}` could not be saved, so the run is still "
                f"awaiting approval. Try again shortly.")
        keyboard = _wfo_gate_keyboard(run_id)
    else:
        # Take the message over, so an earlier tap's late correction cannot hide the rejection.
        state = _begin_wfo_attempt((chat_id, message_id), object())
        try:
            await _answer_callback(bot_token, callback_id, "Rejected.")
            async with state.lock:
                await _edit_message(bot_token, chat_id, message_id,
                                    f"❌ Rejected by {rejected_by}. Run `{run_id}` cancelled.")
        finally:
            _end_wfo_attempt((chat_id, message_id), state)
        return
    await _answer_callback(bot_token, callback_id, answer)
    await _edit_message(bot_token, chat_id, message_id, text, keyboard=keyboard)


async def _resume_approved_run(
    orchestrator: Any,
    run_id: str,
    approved_by: str,
    acked: asyncio.Event,
    message: tuple[str, int, int],
    attempt: object,
    state: _WfoMessageState,
) -> None:
    """Queue an approved run; if the approval was not saved, replace the "Approved" message.

    ``approve_async`` raises ``ApprovalNotPersisted`` when the durable queue cannot save the
    approval; the run then stays parked at the gate. The correction waits for *acked* so this
    tap's optimistic "Approved" edit cannot land after it, and is skipped when a later tap on
    the same message (*attempt* is no longer ``state.latest``) has taken over that message.
    """
    from services.workflow_run_guards import ApprovalNotPersisted

    bot_token, chat_id, message_id = message
    try:
        try:
            await orchestrator.approve_async(run_id, approved_by=approved_by)
            return
        except ApprovalNotPersisted:
            log.warning("Telegram approval of workflow run %s was not saved", run_id)
        await _wait_for_ack(acked)
        async with state.lock:
            if state.latest is not attempt:
                return
            await _edit_message(
                bot_token, chat_id, message_id,
                f"⚠️ Approval of run `{run_id}` could not be saved, so the run is still "
                f"awaiting approval. Try again shortly.",
                keyboard=_wfo_gate_keyboard(run_id),
            )
    finally:
        await _wait_for_ack(acked)  # this tap's handler no longer needs the state
        _end_wfo_attempt((chat_id, message_id), state)


async def _process_wfo_callback(
    bot_token: str,
    callback_id: str,
    chat_id: int,
    message_id: int,
    user_id: int,
    action: str,
    run_id: str | None,
) -> None:
    """Handle an inline Approve/Reject button on a WorkflowOrchestrator
    approval-gate message (Autonomy Charter G1).

    The embedded Telegram bot runs in the same process as the
    WorkflowOrchestrator singleton (``RUN_BACKGROUND_IN_WEB=true``), so this
    calls ``get_workflow_orchestrator()`` directly — no extra HTTP/auth surface.
    The caller (``_process_callback``) has already verified the user is
    allowed and admin.
    """
    if not run_id:
        await _answer_callback(bot_token, callback_id, "Missing run id.")
        return

    try:
        from services.workflow_orchestrator import get_workflow_orchestrator
        orchestrator = get_workflow_orchestrator()
    except Exception as exc:
        log.warning("WorkflowOrchestrator unavailable for wfo callback: %s", exc)
        await _answer_callback(bot_token, callback_id, "Orchestrator unavailable.")
        return

    if action == "wfo_approve":
        try:
            orchestrator.approve(run_id, approved_by=f"telegram:{user_id}")
        except KeyError:
            await _answer_callback(bot_token, callback_id, "Run not found.")
            await _edit_message(
                bot_token, chat_id, message_id,
                f"⚠️ Run `{run_id}` not found — it may have expired or already been resolved.",
            )
            return
        except ValueError as exc:
            await _answer_callback(bot_token, callback_id, "Already resolved.")
            await _edit_message(bot_token, chat_id, message_id, f"ℹ️ Run `{run_id}`: {exc}")
            return

        # Queue the resume FIRST, before the best-effort Telegram UI updates
        # below (Codex P2): if _answer_callback/_edit_message raised a transport
        # error after approve() but before scheduling, the run would be left
        # approved-but-not-queued (stuck awaiting_approval). approve_async is
        # idempotent on the approval transition (the sync approve() above
        # already validated + transitioned the run), and resumes via the FIFO
        # queue / inline fallback without blocking the bot's update loop.
        acked, attempt = asyncio.Event(), object()
        state = _begin_wfo_attempt((chat_id, message_id), attempt)
        _task = asyncio.create_task(_resume_approved_run(
            orchestrator, run_id, f"telegram:{user_id}", acked,
            (bot_token, chat_id, message_id), attempt, state,
        ))
        _bg_tasks.add(_task)
        _task.add_done_callback(_bg_tasks.discard)

        try:
            await _answer_callback(bot_token, callback_id, "Approved — resuming…")
            async with state.lock:
                if state.latest is attempt:  # a newer tap owns the message now
                    await _edit_message(
                        bot_token, chat_id, message_id,
                        f"✅ Approved by telegram:{user_id}. Resuming run `{run_id}`…",
                    )
        finally:
            acked.set()
        return

    if action == "wfo_reject":
        await _reject_wfo_run(
            orchestrator, run_id, f"telegram:{user_id}", callback_id,
            (bot_token, chat_id, message_id),
        )
        return

    await _answer_callback(bot_token, callback_id)


async def _process_update(bot_token: str, update: dict) -> None:
    message = update.get("message") or update.get("edited_message")
    if not message:
        return

    user_id: int = message.get("from", {}).get("id", 0)
    chat_id: int = message.get("chat", {}).get("id", 0)
    text: str = (message.get("text") or "").strip()

    # Silent drop for non-allowlisted users. The throttle logic lives in
    # ``_log_silent_drop`` (module-scope, no ``global``) so a curious operator
    # pushing the bot repeatedly doesn't fill the log with the same line.
    if not _is_allowed(user_id):
        _log_silent_drop(user_id)
        return

    # Rate limiting
    if not _check_rate_limit(user_id):
        await _send_message(bot_token, chat_id, "Rate limit reached. Please wait a minute.")
        return

    # Check for pending approval confirmation
    if text.lower() in ("yes", "confirm", "y"):
        approval = _pop_approval(user_id)
        if approval:
            action = approval["action"]
            payload = approval["payload"]
            if action == "agent":
                await _send_message(bot_token, chat_id, "Running agent task… (this may take a while)")
                try:
                    result = await _proxy_post("/agent/run", payload, use_admin=False)
                    summary = result.get("result", {}).get("summary", str(result))
                    await _send_message(bot_token, chat_id, f"*Agent result:*\n```\n{summary[:3000]}\n```")
                except Exception as exc:
                    await _send_message(bot_token, chat_id, f"Agent failed: {exc}")
            return
        # No pending approval — treat as regular message

    if text.lower() in ("no", "cancel", "n"):
        _pop_approval(user_id)
        await _send_message(bot_token, chat_id, "Cancelled.")
        return

    # Command dispatch
    parts = text.split(maxsplit=2)
    cmd = parts[0].lower().split("@")[0] if parts else ""

    response = ""

    # ── Step 1 inbound-routing commands: /redirect and /paste.
    # Imported lazily so the bot's import surface stays stable when the
    # inbound-routing module is missing (test paths / minimal deploys).
    if cmd == "/redirect":
        try:
            from telegram_inbound_handlers import handle_redirect
            await handle_redirect(bot_token, chat_id, user_id, parts)
        except ImportError as exc:
            log.warning("telegram_bot: inbound_handlers import failed: %s", exc)
            await _send_message(
                bot_token, chat_id,
                "telegram_inbound_handlers is not installed; /redirect is offline.",
            )
        return

    if cmd == "/paste":
        try:
            from telegram_inbound_handlers import handle_paste
            await handle_paste(bot_token, chat_id, user_id, parts)
        except ImportError as exc:
            log.warning("telegram_bot: inbound_handlers import failed: %s", exc)
            await _send_message(
                bot_token, chat_id,
                "telegram_inbound_handlers is not installed; /paste is offline.",
            )
        return

    if cmd == "/help":
        response = (
            "*Available commands:*\n"
            "/status — service health\n"
            "/autonomy — active brain + loop readiness + dispatch\n"
            "/loops — Loop Engineering fleet readiness\n"
            "/models — loaded models\n"
            "/cost — local infra cost estimate\n"
            "/diag — bot config + allowlist diagnostics (admin)\n"
            "/redirect <wfo_xxx|dec_xxx> <new instruction> — mid-flight retarget (admin)\n"
            "/paste <abs path> — read a previously saved paste file (admin)\n"
            "\n*Admin only:*\n"
            "/start|stop|restart <svc> — control ollama|proxy|tunnel|stack\n"
            "/agent <task> — run agent task (requires confirmation)\n"
            "/freebuff <task> — free-NVIDIA coding agent (pick model, review, accept)\n"
            "/keylist — list API keys\n"
            "\n*Mutating control (N5 — service-token-gated):*\n"
            "/setbrain <provider> — switch brain (any of the 14 catalog providers)\n"
            "/merge <pr-number> — merge an approved, CI-green PR via squash\n"
        )

    elif cmd == "/diag":
        if not _is_admin(user_id):
            response = "Permission denied. Admin only."
        else:
            token_present = bool(TELEGRAM_BOT_TOKEN)
            # Mask the token as first-4 … last-4 only when the two regions
            # are guaranteed not to overlap (length ≥ 16). Shorter tokens go
            # to `<too short>` rather than risk leaking the full value.
            safe_token = TELEGRAM_BOT_TOKEN or ""
            if token_present and len(safe_token) >= 16:
                token_prefix = f"`{safe_token[:4]}\u2026{safe_token[-4:]}`"
            elif token_present:
                token_prefix = "`<too short to mask safely>`"
            else:
                token_prefix = "`<empty>`"
            allowed = sorted(ALLOWED_USER_IDS)
            admin = sorted(ADMIN_USER_IDS)
            poller_label = (
                "DISABLED (TELEGRAM_POLLER_DISABLED=true)"
                if _poller_disabled()
                else "ACTIVE (long-polling getUpdates)"
            )

            def _render_ids(ids: list[int]) -> str:
                if not ids:
                    return "EMPTY — messages silently dropped"
                if len(ids) <= 20:
                    return ", ".join(str(i) for i in ids)
                head = ", ".join(str(i) for i in ids[:20])
                return f"{head}, …(+{len(ids) - 20} more)"

            response = (
                "*Telegram bot diagnostic*\n"
                f"Token:        {token_prefix} (`{token_present}`)\n"
                f"Allowed IDs:  `{_render_ids(allowed)}`\n"
                f"Admin IDs:    `{_render_ids(admin)}`\n"
                f"Poller:       {poller_label}\n"
                f"Proxy base:   `{PROXY_BASE_URL}`\n"
                f"You:          `telegram:{user_id}` (admin={'yes' if user_id in ADMIN_USER_IDS else 'no'})\n"
                "If Allowed/Admin are EMPTY, set `TELEGRAM_CHAT_ID` (or "
                "`TELEGRAM_ALLOWED_USER_IDS`) to your numeric Telegram user ID "
                "from @userinfobot, then restart the bot."
            )

    elif cmd == "/status":
        response = await cmd_status(user_id)

    elif cmd == "/autonomy":
        response = await cmd_autonomy(user_id)

    elif cmd == "/loops":
        response = await cmd_loops(user_id)

    elif cmd == "/models":
        response = await cmd_models(user_id)

    elif cmd == "/cost":
        response = await cmd_cost(user_id)

    elif cmd in ("/start", "/stop", "/restart"):
        action = cmd[1:]
        target = parts[1].lower() if len(parts) > 1 else ""
        if cmd == "/start" and not target:
            # Bare /start is the Telegram "begin" tap — greet + show help.
            response = (
                "👋 *FreeBuff bot online.*\n"
                "Send `/freebuff <task>` to edit the repo (pick a model → review → accept).\n"
                "Use /help for all commands."
            )
        elif not target:
            response = f"Usage: {cmd} <ollama|proxy|tunnel|stack>"
        else:
            response = await cmd_control(user_id, action, target)

    elif cmd == "/keylist":
        response = await cmd_keylist(user_id)

    elif cmd == "/setbrain":
        # N5: mutating Telegram control (service-token-gated).
        provider = parts[1].lower() if len(parts) > 1 else ""
        if not provider:
            valid = sorted(all_provider_ids())
            response = f"Usage: /setbrain <provider>  (one of: {valid})"
        else:
            response = await cmd_setbrain(user_id, provider)

    elif cmd == "/merge":
        # N5: mutating Telegram control (service-token-gated).
        pr_arg = parts[1] if len(parts) > 1 else ""
        if not pr_arg:
            response = "Usage: /merge <pr-number> (e.g. /merge 855)"
        else:
            response = await cmd_merge(user_id, pr_arg)

    elif cmd == "/freebuff":
        task = " ".join(parts[1:]) if len(parts) > 1 else ""
        await cmd_freebuff(user_id, chat_id, bot_token, task)
        return

    elif cmd == "/agent":
        if not _is_admin(user_id):
            response = "Permission denied. Admin only."
        else:
            task = " ".join(parts[1:]) if len(parts) > 1 else ""
            if not task:
                response = "Usage: /agent <task description>"
            else:
                _request_approval(user_id, "agent", {"instruction": task})
                response = (
                    f"*Agent task:* `{task[:200]}`\n"
                    f"Reply *yes* within {APPROVAL_TIMEOUT_SECONDS}s to confirm, or *no* to cancel."
                )

    else:
        # ── Step 1 plain-text routing + big-paste policy + reply-to-decision ──
        # Bare message (no `/` command). Big-paste check first so a 5k-char wall
        # of text gets persisted to disk and replied with a pointer instead of
        # tripping Telegram's 4096-char hard cap.
        try:
            from telegram_inbound_handlers import (
                _handle_big_paste,
                _route_plain_text,
                _resolve_reply_to_decision,
            )
            # Reply-to-decision: when the operator replies to a bot message that
            # was linked to a pending decision via bot_message_links, surface the
            # decision context inline so the operator can confirm before executing.
            linked = await _resolve_reply_to_decision(message)
            if linked is not None:
                decision_id = linked.get("decision_id") or ""
                run_id = linked.get("run_id") or ""
                ref = f"`{decision_id}` (run `{run_id}`)" if run_id else f"`{decision_id}`"
                await _send_message(
                    bot_token, chat_id,
                    f"↩️ Reply-to detected → decision {ref}\n"
                    f"Use `/redirect {decision_id.split('_', 1)[1] if '_' in decision_id else decision_id} <new instruction>` to retarget, "
                    f"or send a new plain-text message to dispatch a fresh run.",
                )
                return

            # Big-paste policy: write to disk + short pointer reply.
            if await _handle_big_paste(bot_token, chat_id, user_id, text):
                return
            # Plain-text fallback: classify + route.
            await _route_plain_text(bot_token, chat_id, user_id, text)
        except ImportError as exc:
            log.warning("telegram_bot: inbound_handlers import failed (plain-text path): %s", exc)
            await _send_message(
                bot_token, chat_id,
                "Unknown command. Use /help to see available commands.",
            )

    if response:
        await _send_message(bot_token, chat_id, response)


# ─── Long-poll main loop ───────────────────────────────────────────────────────

async def _tg_call(method: str, params: dict | None = None, *, timeout: float = 35.0) -> dict:
    """Call a Telegram Bot API method and return the parsed JSON (best-effort).

    ``timeout`` defaults to 35s for the long-poll path; callers that must return
    quickly (e.g. the diag endpoint's getWebhookInfo) pass a short one so a slow
    or unreachable Telegram API cannot stall the request.
    """
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.get(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}",
                params=params or {},
            )
        return r.json()
    except Exception as exc:  # network / decode errors shouldn't crash startup
        return {"ok": False, "description": f"request failed: {exc}"}


async def get_webhook_info() -> dict[str, Any]:
    """Fetch Telegram's live getWebhookInfo, distilled to the fields that
    diagnose a dead poller.

    A non-empty ``url`` means a webhook is registered, so ``getUpdates`` is
    rejected with 409 and long-polling cannot consume taps until the webhook is
    deleted. A ``pending_update_count`` that stays above zero (and grows) means
    updates are queued but nothing is draining them — the exact signature of
    "the card arrives but the button does nothing". ``last_error_message`` is
    Telegram's own note on the most recent failed delivery. Best-effort: returns
    ``{"ok": False, ...}`` rather than raising.
    """
    resp = await _tg_call("getWebhookInfo", timeout=8.0)
    if not resp.get("ok"):
        return {"ok": False, "description": resp.get("description", "getWebhookInfo failed")}
    result = resp.get("result", {}) or {}
    return {
        "ok": True,
        "webhook_url": result.get("url") or "",
        "has_webhook": bool(result.get("url")),
        "pending_update_count": result.get("pending_update_count", 0),
        "last_error_message": result.get("last_error_message", ""),
        "last_error_date": result.get("last_error_date", 0),
    }


async def run_bot() -> None:
    # Re-parse allowlists from the environment at startup so the bot is robust to
    # import order (e.g. when launched in-process by the web service after env is set).
    global ALLOWED_USER_IDS, ADMIN_USER_IDS, TELEGRAM_BOT_TOKEN
    ALLOWED_USER_IDS, ADMIN_USER_IDS = _resolve_bot_user_ids(
        os.environ.get("TELEGRAM_ALLOWED_USER_IDS", ""),
        os.environ.get("TELEGRAM_ADMIN_USER_IDS", ""),
        os.environ.get("TELEGRAM_CHAT_ID", ""),
    )

    if not TELEGRAM_BOT_TOKEN:
        log.warning(
            "TELEGRAM_BOT_TOKEN is not set — telegram bot is disabled. "
            "Set TELEGRAM_BOT_TOKEN in the environment to enable it."
        )
        return
    # Defensively strip any internal whitespace from the token (common copy-paste error).
    safe_token = "".join(TELEGRAM_BOT_TOKEN.split())
    if safe_token != TELEGRAM_BOT_TOKEN:
        TELEGRAM_BOT_TOKEN = safe_token  # allow the global to be reassigned
        log.warning(
            "TELEGRAM_BOT_TOKEN contained whitespace — stripped to %d chars. "
            "Fix the env var to avoid this warning.",
            len(TELEGRAM_BOT_TOKEN),
        )
    if not ALLOWED_USER_IDS:
        raw = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "")
        chat_raw = os.environ.get("TELEGRAM_CHAT_ID", "")
        log.error(
            "Neither TELEGRAM_ALLOWED_USER_IDS nor TELEGRAM_CHAT_ID produced any "
            "numeric IDs (TELEGRAM_ALLOWED_USER_IDS=%r, TELEGRAM_CHAT_ID=%r). "
            "Use the NUMERIC id from @userinfobot (e.g. 8120976), comma-separated — "
            "not your @username, and without quotes. No one can use the bot.",
            raw,
            chat_raw,
        )
        return

    # Single-poller guard (issue #656). Telegram allows only ONE getUpdates
    # consumer per bot token; running a second poller (e.g. the embedded
    # in-web bot AND the dedicated worker on the same token) triggers a storm
    # of 409 "conflict" / 429 "Too Many Requests" errors and neither receives
    # updates reliably. Set TELEGRAM_POLLER_DISABLED=true on the service that
    # should NOT poll (typically the web service, leaving the dedicated worker
    # to own the long-poll). Env is per-service, so this disables exactly one.
    if _poller_disabled():
        log.info(
            "TELEGRAM_POLLER_DISABLED is set — this process will NOT long-poll "
            "getUpdates (another instance owns the bot token)."
        )
        # Idle instead of returning (Codex P2): a dedicated worker whose entry
        # point is run_bot() (e.g. scripts/run_freebuff_bot.py) would otherwise
        # exit immediately and churn/restart on Render. Block forever so the
        # process stays healthy without polling. When run_bot() is launched as a
        # background task inside the web service, this idle task is simply never
        # the poller. Cancellation (shutdown) breaks out cleanly.
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            log.info("Disabled-poller idle task cancelled — exiting run_bot().")
        return

    # Verify the token and identify the bot — surfaces a bad token immediately
    # in the logs instead of silently failing to receive messages.
    me = await _tg_call("getMe")
    if not me.get("ok"):
        log.error("Telegram getMe failed (%s). Check TELEGRAM_BOT_TOKEN.", me.get("description"))
        return
    bot_username = me.get("result", {}).get("username", "?")
    log.info(
        "Bot @%s online. Allowed users: %s  Admin users: %s",
        bot_username, ALLOWED_USER_IDS, ADMIN_USER_IDS,
    )

    # If this bot was previously set up with a webhook (or is being "reused"),
    # getUpdates is rejected with HTTP 409 until the webhook is removed. Clear it
    # so long-polling works for the reused bot.
    dw = await _tg_call("deleteWebhook")
    log.info("Cleared any existing webhook (deleteWebhook ok=%s).", dw.get("ok"))

    offset = 0
    # Exponential backoff for repeated errors (conflict / 429 / 5xx / network)
    # so a transient outage or a second poller does not generate a tight error
    # storm. Resets to the floor after any successful poll. (issue #656)
    _BACKOFF_FLOOR = 5.0
    _BACKOFF_CEIL = 60.0
    backoff = _BACKOFF_FLOOR

    while True:
        try:
            async with httpx.AsyncClient(timeout=35.0) as client:
                r = await client.get(
                    f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates",
                    params={
                        "offset": offset,
                        "timeout": 30,
                        "allowed_updates": ["message", "callback_query"],
                    },
                )
            data = r.json()
            if not data.get("ok"):
                desc = str(data.get("description", ""))
                error_code = data.get("error_code")
                # Honour Telegram's own retry_after hint (429) when present.
                retry_after = 0
                try:
                    retry_after = int((data.get("parameters") or {}).get("retry_after") or 0)
                except (TypeError, ValueError):
                    retry_after = 0

                if error_code == 409 or "conflict" in desc.lower() or "webhook" in desc.lower():
                    log.error(
                        "getUpdates conflict: %s — another process/instance is polling "
                        "this bot token, or a webhook is set. Set TELEGRAM_POLLER_DISABLED=true "
                        "on the duplicate service (see issue #656). Re-clearing webhook; "
                        "backing off %.0fs.", desc, backoff,
                    )
                    await _tg_call("deleteWebhook")
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, _BACKOFF_CEIL)
                elif error_code == 429:
                    wait = max(retry_after, backoff)
                    log.warning("getUpdates rate-limited (429) — retrying in %.0fs.", wait)
                    await asyncio.sleep(wait)
                    backoff = min(backoff * 2, _BACKOFF_CEIL)
                else:
                    log.error("getUpdates error: %s — backing off %.0fs.", data, backoff)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, _BACKOFF_CEIL)
                continue

            # Successful poll — reset the backoff floor and stamp the heartbeat
            # so /api/telegram/diag can prove the consumer is actually running.
            backoff = _BACKOFF_FLOOR
            global _LAST_SUCCESSFUL_POLL_TS
            _LAST_SUCCESSFUL_POLL_TS = time.time()
            for update in data.get("result", []):
                offset = update["update_id"] + 1
                try:
                    if update.get("callback_query"):
                        await _process_callback(TELEGRAM_BOT_TOKEN, update["callback_query"])
                    else:
                        await _process_update(TELEGRAM_BOT_TOKEN, update)
                except Exception as exc:
                    log.exception("Error processing update %d: %s", update.get("update_id"), exc)

        except asyncio.CancelledError:
            log.info("Bot stopped.")
            return
        except Exception as exc:
            log.error("Long-poll error: %s — retrying in %.0fs.", exc, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _BACKOFF_CEIL)


if __name__ == "__main__":
    asyncio.run(run_bot())
