"""services/brain_watchdog.py — Brain health watchdog.

Monitors the active brain provider for consecutive failures and auto-fails-
over to the next provider in RECOMMENDED_PROVIDER_PRIORITY when the threshold
is hit. Persists the new provider via the brain config store and pages
Telegram.

Usage (in-process daemon started by the backend)::

    watchdog = BrainWatchdog(max_failures=3)
    watchdog.record_failure("cerebras")   # call on each provider error
    watchdog.record_success("cerebras")   # resets the counter on success

Or as a standalone probe::

    python -m services.brain_watchdog   # one-shot liveness check
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import time
from typing import Any

log = logging.getLogger("brain-watchdog")

_DEFAULT_MAX_FAILURES = int(os.environ.get("BRAIN_WATCHDOG_MAX_FAILURES", "3"))

from packages.ai import brain_config as _bcs  # noqa: E402


def _classify_failure_cause(status_code: int | None) -> str:
    """Human-readable cause for a provider failure HTTP status.

    Turns a bare status into the operator's next action, so a failure log tells
    a dead key apart from a transient limit at a glance. Returns ``""`` when the
    status is unknown, so the log degrades to the historical "failure #N" line
    rather than inventing a cause.
    """
    if status_code is None:
        return ""
    if status_code in (401, 403):
        return f"auth failed (HTTP {status_code}) — check/rotate the API key"
    if status_code == 402:
        return f"payment required (HTTP {status_code}) — free quota exhausted"
    if status_code in (429, 419):
        return f"rate limited (HTTP {status_code}) — transient, backs off"
    if status_code == 404:
        return f"model not found (HTTP {status_code}) — check the model id"
    if status_code >= 500:
        return f"provider server error (HTTP {status_code}) — transient"
    return f"HTTP {status_code}"


def _is_provider_actually_available(provider: str) -> bool:
    """Check if a provider is actually available (not just has a key).

    Unlike ``brain_config.provider_key_present()``, this also checks:
    - For ollama: is OLLAMA_BASE_URL or OLLAMA_BASE actually set? On Render
      free tier, ollama is "present" (key_present returns True) but not
      reachable without a tunnel URL. Without this check, the watchdog
      fails over to ollama and tasks still fail.
    - For cloud providers: is the API key set? (same as provider_key_present)
    """
    provider = BrainWatchdog._normalize_provider(provider)
    if provider == "ollama":
        # Ollama is only available if a base URL is configured (tunnel or localhost)
        ollama_url = (
            os.environ.get("OLLAMA_BASE_URL", "").strip()
            or os.environ.get("OLLAMA_BASE", "").strip()
        )
        if not ollama_url:
            log.debug("watchdog: ollama skipped — no OLLAMA_BASE_URL/OLLAMA_BASE set")
            return False
        return True
    return _bcs.provider_key_present(provider)


# Saves made by the platform itself. Anything else (an admin on the Brain card, a
# service token) is the operator's choice, which the watchdog must not overwrite.
_AUTOMATIC_ACTORS = (
    "brain_watchdog", "cold_start", "startup_migration", "self_heal",
    "auto_model_retirement", "system",
)


def _operator_chose(cfg: object) -> bool:
    """Whether the saved BrainConfig was picked by a person rather than the platform."""
    if not str(getattr(cfg, "updated_at", "") or "").strip():
        return False
    actor = str(getattr(cfg, "updated_by", "") or "").strip().lower()
    if not actor:
        return False
    # The Brain card saves the admin's email, so any address is a person's pick,
    # even one shaped like an automatic actor (system_admin@...).
    if "@" in actor:
        return True
    # Exact names or "<name>_" / "<name>:" variants, so an admin whose email merely
    # starts with one of these words (systems-team@...) still counts as a person.
    return not any(
        actor == name or actor.startswith((f"{name}_", f"{name}:"))
        for name in _AUTOMATIC_ACTORS
    )


async def _persist_preset(new_provider: str) -> bool:
    """Save *new_provider*'s preset as the BrainConfig, unless the operator chose one.

    The agent loop obeys the saved config at any cache age, so overwriting an
    operator's pick pinned every task to the preset's model. When that model was
    down (2026-12-20: NVIDIA's degraded nemotron-3-ultra), every task blocked at
    planning and nothing ever switched back. Per-call failover already routes
    around a failing provider; only a config the platform itself saved is
    replaced. Returns whether a config was written.
    """
    from packages.ai.brain_config import BrainConfigPatch, get_brain_config_store

    store = await get_brain_config_store()
    current = await store.get_brain_config()
    if _operator_chose(current):
        log.warning(
            "Brain watchdog: keeping the operator's Brain config (%s, saved by %s); "
            "per-call failover routes around %s failures",
            current.primary_provider, current.updated_by, current.primary_provider,
        )
        return False
    preset = _bcs.PROVIDER_PRESETS.get(new_provider)
    if not preset:
        return False
    patch = BrainConfigPatch(
        primary_provider=new_provider,  # type: ignore[arg-type]
        planner_model=preset.get("planner"),
        executor_model=preset.get("executor"),
        verifier_model=preset.get("verifier"),
        judge_model=preset.get("judge"),
    )
    # Re-checked under the store lock: an admin save may land after the read above.
    applied = await store.set_brain_config(patch, actor="brain_watchdog", skip_if=_operator_chose)
    if applied.updated_by != "brain_watchdog":
        log.warning("Brain watchdog: keeping the Brain config %s saved meanwhile", applied.updated_by)
        return False
    # Reads prefer the Mongo document, so a write that only reached the sqlite
    # mirror is reverted when the cache expires. Reporting that as a switch would
    # announce a failover that does not survive the next read.
    if getattr(store, "last_mongo_persisted", True) is False:
        log.warning(
            "Brain watchdog: failover to %s reached the mirror only — not announced",
            new_provider,
        )
        return False
    log.info("Brain watchdog: persisted failover to %s", new_provider)
    return True


class BrainWatchdog:
    """Monitors provider health and triggers failover on consecutive failures."""

    def __init__(self, max_failures: int = _DEFAULT_MAX_FAILURES) -> None:
        self.max_failures = max_failures
        self._failure_counts: dict[str, int] = {}
        self._last_failover: float = 0
        self._failover_log: list[dict[str, Any]] = []

    @staticmethod
    def _normalize_provider(provider: str) -> str:
        """Normalize provider names to the short form used in RECOMMENDED_PROVIDER_PRIORITY.

        The codebase uses two name forms interchangeably:
        - Short: "nvidia", "ollama", "cerebras", "groq" (RECOMMENDED_PROVIDER_PRIORITY)
        - Long:  "nvidia-nim", "ollama-local" (DB provider_id, agent/loop.py)

        This maps both forms to the short form so the watchdog's failure counts
        and failover logic work regardless of which name the caller uses.
        """
        p = (provider or "").strip().lower()
        # Strip common suffixes: -nim, -local, -cloud
        for suffix in ("-nim", "-local", "-cloud"):
            if p.endswith(suffix):
                p = p[: -len(suffix)]
                break
        return p

    def record_success(self, provider: str) -> None:
        """Reset failure counter for a provider after a successful call."""
        provider = self._normalize_provider(provider)
        if self._failure_counts.get(provider, 0) > 0:
            log.info("Brain watchdog: %s recovered (was at %d failures)",
                     provider, self._failure_counts[provider])
        self._failure_counts[provider] = 0

    def record_failure(self, provider: str, status_code: int | None = None) -> str | None:
        """Record a provider failure. Returns the new provider if failover triggered.

        ``status_code`` is the HTTP status of the failing call when the caller
        knows it. It is logged as a human-readable cause so the failure log can
        answer "is this key dead or just rate-limited?" — the two need opposite
        responses (rotate the key vs wait it out), and "failure #N" alone can
        tell them apart for no one.
        """
        provider = self._normalize_provider(provider)
        count = self._failure_counts.get(provider, 0) + 1
        self._failure_counts[provider] = count
        cause = _classify_failure_cause(status_code)
        log.warning("Brain watchdog: %s failure #%d (threshold=%d)%s",
                    provider, count, self.max_failures,
                    f" — {cause}" if cause else "")

        if count >= self.max_failures:
            return self._trigger_failover(provider)
        return None

    def _trigger_failover(self, failed_provider: str) -> str | None:
        """Fail over to the next available provider."""
        failed_provider = self._normalize_provider(failed_provider)
        candidates = [
            p for p in _bcs.RECOMMENDED_PROVIDER_PRIORITY
            if p != failed_provider and _is_provider_actually_available(p)
        ]
        if not candidates:
            log.error("Brain watchdog: no failover candidates available "
                      "(all providers down or no keys configured)")
            return None

        new_provider = candidates[0]
        self._failure_counts[failed_provider] = 0
        self._last_failover = time.time()

        entry = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "from_provider": failed_provider,
            "to_provider": new_provider,
            "failure_count": self.max_failures,
        }
        self._failover_log.append(entry)
        log.warning("Brain watchdog: FAILOVER %s -> %s after %d consecutive failures",
                    failed_provider, new_provider, self.max_failures)

        self._persist_failover(failed_provider, new_provider)
        return new_provider

    def _persist_failover(self, failed_provider: str, new_provider: str) -> None:
        """Persist the new provider in the brain config store (fire-and-forget).

        Uses the proper async BrainConfigStore.set_brain_config() API via the
        process-wide singleton so the in-memory cache is immediately updated.
        Runs in a background task so this method stays synchronous (it's called
        from sync record_failure → _trigger_failover). Errors are logged — the
        failover is best-effort and must never break the request path.
        """
        async def _apply() -> None:
            try:
                # Announce only a switch that happened: a kept operator config
                # means the agency is still on the saved provider.
                if await _persist_preset(new_provider):
                    # In a fresh context: the run that triggered this may have ended by now, and
                    # its expired lease would stop the notice.
                    contextvars.Context().run(self._notify_failover, failed_provider, new_provider)
            except Exception as exc:
                log.error("Brain watchdog: failed to persist failover: %s", exc)

        try:
            asyncio.create_task(_apply())
        except RuntimeError:
            # No event loop running (e.g. in a sync script context) — skip persistence
            log.debug("Brain watchdog: no event loop — skipping persistence of failover to %s", new_provider)

    def _notify_failover(self, old: str, new: str) -> None:
        """Send a Telegram notification about the failover."""
        try:
            from telegram_service import NotificationDispatcher
            dispatcher = NotificationDispatcher()
            dispatcher.send_manual_notification(
                f"Brain watchdog: FAILOVER {old} -> {new} "
                f"after {self.max_failures} consecutive failures. "
                f"The agency is now using {new}."
            )
        except Exception as exc:
            log.warning("Brain watchdog: Telegram notify failed (non-fatal): %s", exc)

    @property
    def failover_log(self) -> list[dict[str, Any]]:
        return list(self._failover_log)

    def status(self) -> dict[str, Any]:
        return {
            "failure_counts": dict(self._failure_counts),
            "max_failures": self.max_failures,
            "last_failover": self._last_failover,
            "failover_count": len(self._failover_log),
        }


_watchdog: BrainWatchdog | None = None


def get_watchdog() -> BrainWatchdog:
    """Return the shared BrainWatchdog singleton."""
    global _watchdog
    if _watchdog is None:
        _watchdog = BrainWatchdog()
    return _watchdog


def reset_watchdog() -> None:
    """Reset the singleton (test helper)."""
    global _watchdog
    _watchdog = None
