"""services/operator_brain_provider.py — the operator's self-hosted brain for the failover chain.

The task brain's failover chain (``services.brain_failover``) is built from
environment variables, so a home PC the operator registered in the dashboard
(Providers → default, reached through a key-protected tunnel) was never in it:
the cloud has no ``OLLAMA_BASE``. Tasks then failed with "All brain providers
exhausted" whenever the free cloud tiers were rate-limited, while the PC sat idle
(2026-12-13).

:func:`operator_local_brain` returns the provider record the operator marked as
default when it is self-hosted (local, LAN or tunnel), so the chain's local entry
can use its URL, key and model and try it first. The read is cached and never
runs on the event loop: the first Mongo read can take seconds.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import threading
import time
from typing import Any
from urllib.parse import urlparse

log = logging.getLogger("qwen-proxy")

_CACHE_TTL_SEC = 30.0
_SERVABLE_TYPES = frozenset({"ollama", "openai-compatible"})
# Tunnels that put a machine on a public hostname. An unknown public host is NOT
# treated as self-hosted: the router's tier helper files every unrecognised host
# under "windows_server", which would promote a cloud gateway to the front.
_TUNNEL_HOST_SUFFIXES = (
    ".ngrok-free.dev", ".ngrok-free.app", ".ngrok.app", ".ngrok.dev", ".ngrok.io",
    ".trycloudflare.com", ".ts.net", ".loca.lt", ".localhost.run",
)
_LOCAL_HOSTNAMES = frozenset({"localhost", "ollama", "host.docker.internal"})


def _is_self_hosted(provider_type: str, base_url: str) -> bool:
    """True for an Ollama record, or a URL on this machine, the LAN or a tunnel."""
    if provider_type == "ollama":
        return True
    host = (urlparse(base_url).hostname or "").lower()
    if host in _LOCAL_HOSTNAMES or host.endswith(".local"):
        return True
    if host.endswith(_TUNNEL_HOST_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback

_cache: tuple[dict[str, str] | None, float] = (None, 0.0)
_refreshing = threading.Event()


def _select(records: list[dict[str, Any]]) -> dict[str, str] | None:
    """The default, self-hosted, servable record from *records*, as connection details."""
    for rec in records:
        if not rec.get("is_default") or rec.get("enabled") is False:
            continue
        provider_type = str(rec.get("type") or "").strip().lower()
        base_url = str(rec.get("base_url") or "").strip().rstrip("/")
        if provider_type not in _SERVABLE_TYPES or not base_url:
            continue
        if not _is_self_hosted(provider_type, base_url):
            continue
        return {
            "provider_id": str(rec.get("provider_id") or ""),
            "name": str(rec.get("name") or "Operator's local brain"),
            "base_url": base_url,
            "api_key": str(rec.get("api_key") or "").strip(),
            "default_model": str(rec.get("default_model") or "").strip(),
        }
    return None


def _read_records() -> list[dict[str, Any]] | None:
    """Provider records from Mongo, or ``None`` when Mongo is not configured or down."""
    from services.brain_failover import _mongo_db, _mongo_unavailable

    db = _mongo_db()
    if db is None:
        return None
    try:
        return list(db.providers.find({"is_default": True}))
    except Exception as exc:  # noqa: BLE001 - an outage keeps the env-only chain
        _mongo_unavailable(exc)
        return None


def _refresh() -> dict[str, str] | None:
    global _cache
    records = _read_records()
    previous = _cache[0]
    if records is None:
        # Mongo unreachable: keep the last known record rather than dropping
        # the PC from the chain over a database blip.
        _cache = (previous, time.time())
        return previous
    chosen = _select(records)
    _cache = (chosen, time.time())
    if chosen != previous:
        from services.brain_failover import get_failover_manager

        # Rebuild the chain now rather than at its next 60 s tick.
        get_failover_manager()._last_registry_build = 0.0
        log.info(
            "brain_failover: operator local brain %s",
            f"{chosen['provider_id']} at {chosen['base_url']}" if chosen else "cleared",
        )
    return chosen


def _refresh_in_background() -> None:
    if _refreshing.is_set():
        return
    _refreshing.set()

    def _run() -> None:
        try:
            _refresh()
        except Exception:  # noqa: BLE001 - a failed refresh keeps the last value
            log.exception("brain_failover: operator local brain refresh failed")
        finally:
            _refreshing.clear()

    threading.Thread(target=_run, name="operator-brain-refresh", daemon=True).start()


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def operator_local_brain() -> dict[str, str] | None:
    """Connection details of the operator's default self-hosted provider, or ``None``.

    Sync and never raises. On the event loop it serves the cached value and
    refreshes in a thread; elsewhere a stale cache is refreshed in place.
    """
    chosen, read_at = _cache
    if time.time() - read_at < _CACHE_TTL_SEC:
        return chosen
    if _on_event_loop():
        _refresh_in_background()
        return chosen
    try:
        return _refresh()
    except Exception:  # noqa: BLE001
        log.exception("brain_failover: operator local brain read failed")
        return chosen


def reset_cache() -> None:
    """Forget the cached record (tests)."""
    global _cache
    _cache = (None, 0.0)
