"""packages/telemetry/egress_meter.py — how many bytes this process sends, and to whom.

Render bills **outbound** bandwidth only, and the Hobby workspace includes 5 GB a
month. The workspace was suspended on 2026-11-16 at 6.9 GB, 6.85 GB of it
"Service-Initiated": bytes the backend itself sent (LLM prompts, MongoDB Atlas
writes, telemetry uploads). Render's dashboard does not say which destination took
them, so this meter counts them:

* every httpx request (headers and declared body length) per destination host, by
  wrapping httpx's per-hop send, the same hook ``packages.security.bedrock_guard``
  uses;
* every MongoDB write command (insert, update, findAndModify, delete) by its BSON
  size, through a pymongo command listener (Motor uses pymongo underneath).

Once an hour it logs one line with the total and the top destinations, so a few
hours of production name the biggest sender. Counting is in-memory and cheap; it
never raises into the request it measures.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

log = logging.getLogger("qwen-proxy")

REPORT_INTERVAL_SEC = 3600.0
_TOP = 8
_MONGO_WRITES = frozenset({"insert", "update", "findAndModify", "delete"})

_lock = threading.Lock()
_window: dict[str, int] = {}
_window_started = time.monotonic()
_installed_httpx = False
_installed_mongo = False
_reporter: threading.Thread | None = None


def record(destination: str, nbytes: int) -> None:
    """Add *nbytes* sent to *destination* to the current window. Never raises."""
    if nbytes <= 0:
        return
    key = destination or "?"
    with _lock:
        _window[key] = _window.get(key, 0) + int(nbytes)


def snapshot() -> dict[str, int]:
    """Bytes per destination in the current window (a copy)."""
    with _lock:
        return dict(_window)


def reset() -> None:
    """Start a new window. For tests and after each report."""
    global _window_started
    with _lock:
        _window.clear()
        _window_started = time.monotonic()


def _request_bytes(request: Any) -> int:
    """Request line + headers + declared body. Streaming bodies count their headers only."""
    try:
        headers = request.headers
        size = len(request.method) + len(str(request.url)) + 12
        size += sum(len(k) + len(v) + 4 for k, v in headers.raw)
        length = headers.get("content-length")
        if length and length.isdigit():
            size += int(length)
        return size
    except Exception:  # noqa: BLE001 - a measurement must never fail the request
        return 0


def _host(request: Any) -> str:
    try:
        return str(request.url.host or "?")
    except Exception:  # noqa: BLE001
        return "?"


def install_httpx_meter() -> bool:
    """Wrap httpx's per-hop send once per process. Returns True when newly installed."""
    global _installed_httpx
    if _installed_httpx:
        return False
    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx is a hard requirement
        return False
    target = "_send_single_request" if hasattr(httpx.Client, "_send_single_request") else "send"
    sync_send = getattr(httpx.Client, target)
    async_send = getattr(httpx.AsyncClient, target)

    def metered_send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        record(_host(request), _request_bytes(request))
        return sync_send(self, request, *args, **kwargs)

    async def metered_async_send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        record(_host(request), _request_bytes(request))
        return await async_send(self, request, *args, **kwargs)

    setattr(httpx.Client, target, metered_send)
    setattr(httpx.AsyncClient, target, metered_async_send)
    _installed_httpx = True
    return True


def _mongo_listener() -> Any:
    from pymongo import monitoring

    class _WriteBytes(monitoring.CommandListener):
        def started(self, event: Any) -> None:
            if event.command_name not in _MONGO_WRITES:
                return
            try:
                import bson

                record(f"mongodb:{event.command_name}", len(bson.encode(event.command)))
            except Exception:  # noqa: BLE001 - never fail the write being measured
                return

        def succeeded(self, event: Any) -> None:
            return None

        def failed(self, event: Any) -> None:
            return None

    return _WriteBytes()


def install_mongo_meter() -> bool:
    """Register the write-size listener for MongoDB clients created from now on."""
    global _installed_mongo
    if _installed_mongo:
        return False
    try:
        from pymongo import monitoring

        monitoring.register(_mongo_listener())
    except Exception as exc:  # noqa: BLE001 - no pymongo means nothing to measure
        log.debug("egress meter: MongoDB listener not registered: %s", exc)
        return False
    _installed_mongo = True
    return True


def report_line() -> str:
    """One log line for the window so far: total and the top destinations."""
    data = snapshot()
    with _lock:
        minutes = max((time.monotonic() - _window_started) / 60.0, 0.01)
    total = sum(data.values())
    top = sorted(data.items(), key=lambda kv: kv[1], reverse=True)[:_TOP]
    parts = ", ".join(f"{dest} {nbytes / 1_048_576:.2f} MB" for dest, nbytes in top)
    return (f"egress meter: {total / 1_048_576:.2f} MB sent in {minutes:.0f} min "
            f"(~{total / 1_048_576 / minutes * 60:.1f} MB/h); top: {parts or 'none'}")


def _report_forever(interval: float) -> None:
    while True:
        time.sleep(interval)
        try:
            log.info(report_line())
            reset()
        except Exception:  # noqa: BLE001 - the reporter must outlive any one report
            log.debug("egress meter: report failed", exc_info=True)


def start_unless_testing() -> bool:
    """Start the meter unless the test suite is running. Call before any DB client exists.

    ``monitoring.register`` only reaches MongoDB clients created after it, so each
    entry point (``proxy.py``, ``backend/server.py``, ``worker_main.py``) calls this
    right after loading ``.env`` and before importing anything that opens a client.
    """
    try:
        from packages.config import settings

        if settings.is_testing:
            return False
    except Exception:  # noqa: BLE001 - an unreadable flag must not stop the server
        return False
    return start()


def start(interval: float = REPORT_INTERVAL_SEC) -> bool:
    """Install both meters and the hourly reporter thread. Idempotent."""
    global _reporter
    install_httpx_meter()
    install_mongo_meter()
    if _reporter is not None:
        return False
    _reporter = threading.Thread(target=_report_forever, args=(interval,),
                                 name="egress-meter", daemon=True)
    _reporter.start()
    return True
