"""Reach the Gemini API over the address family Google accepts.

Google decides whether a caller is in a supported country from the caller's IP
address, and keeps separate records for IPv4 and IPv6. A hosting range recorded
under the wrong country gets ``400 User location is not supported for the API
use`` with a valid key in a supported country, sometimes on one family only.

On that answer the request is sent over IPv4, then IPv6, and the first that works
is kept until it stops working. When neither works, nothing is retried for
an hour. Every other answer, and every other host, is untouched.
"""
from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import urlsplit
from urllib.request import getproxies

import httpx

log = logging.getLogger("qwen-proxy")

GEMINI_HOST = "generativelanguage.googleapis.com"
_REFUSAL = b"user location is not supported"
_RETRY_AFTER_SEC = 3600.0
_CONNECT_TIMEOUT_SEC = 5.0
# Binding the local end to one family's wildcard address restricts the
# connection to that family.
_LOCAL_ADDRESS = {"ipv4": "0.0.0.0", "ipv6": "::"}  # nosec B104 - outbound only
# Nothing reached Google, so sending again cannot run a request twice. Any later
# failure is the caller's to handle.
_NOT_CONNECTED = (httpx.ConnectError, httpx.ConnectTimeout)

_working: str | None = None
_no_retry_before: float = 0.0


def reset_gemini_transport() -> None:
    """Forget which address family works."""
    global _working, _no_retry_before
    _working, _no_retry_before = None, 0.0


class GeminiTransport(httpx.AsyncBaseTransport):
    """Sends normally, and tries IPv4 and IPv6 when Google refuses the location."""

    def __init__(self, **options: Any) -> None:
        self._options = options
        self._by_family: dict[str | None, httpx.AsyncBaseTransport] = {}

    def _transport(self, family: str | None) -> httpx.AsyncBaseTransport:
        if family not in self._by_family:
            options = dict(self._options)
            if family is not None:
                options["local_address"] = _LOCAL_ADDRESS[family]
            self._by_family[family] = httpx.AsyncHTTPTransport(**options)
        return self._by_family[family]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        used, response = await self._send(request)
        if not await _location_refused(response):
            return response
        # A streamed upload cannot be sent twice.
        if time.monotonic() < _no_retry_before or not isinstance(request.stream, httpx.ByteStream):
            return response
        return await self._try_families(request, response, used)

    async def _send(self, request: httpx.Request) -> tuple[str | None, httpx.Response]:
        """Send over the remembered family, or normally when it no longer connects."""
        global _working
        used = _working
        if used is not None:
            try:
                return used, await self._transport(used).handle_async_request(request)
            except _NOT_CONNECTED:
                if _working == used:
                    _working = None
        return None, await self._transport(None).handle_async_request(request)

    async def _try_families(
        self, request: httpx.Request, refused: httpx.Response, used: str | None
    ) -> httpx.Response:
        global _working, _no_retry_before
        outcomes: list[str] = []
        for family in _LOCAL_ADDRESS:
            if family == used:
                outcomes.append(f"{family}: refused")
                continue
            try:
                response = await self._transport(family).handle_async_request(_copy(request))
                if not await _location_refused(response):
                    _working = family
                    log.warning("gemini: Google refused this server's location; %s works, using it", family)
                    return response
                outcomes.append(f"{family}: refused")
            except _NOT_CONNECTED as exc:
                outcomes.append(f"{family}: {type(exc).__name__}")
        if _working != used:
            return refused  # Another request found a working family meanwhile.
        _working, _no_retry_before = None, time.monotonic() + _RETRY_AFTER_SEC
        log.warning("gemini: Google refuses this server's location (%s)", ", ".join(outcomes))
        return refused

    async def aclose(self) -> None:
        for transport in self._by_family.values():
            await transport.aclose()


def _copy(request: httpx.Request) -> httpx.Request:
    """The same request with a short connect timeout: a missing IPv6 route may hang."""
    timeout = dict(request.extensions.get("timeout") or {})
    timeout["connect"] = min(timeout.get("connect") or _CONNECT_TIMEOUT_SEC, _CONNECT_TIMEOUT_SEC)
    return httpx.Request(
        request.method, request.url, headers=request.headers, stream=request.stream,
        extensions={**request.extensions, "timeout": timeout},
    )


async def _location_refused(response: httpx.Response) -> bool:
    if response.status_code != 400:
        return False
    return _REFUSAL in (await response.aread()).lower()


def gemini_mounts(**options: Any) -> dict[str, httpx.AsyncBaseTransport]:
    """``mounts`` for a client shared by every provider; only Gemini's host is routed."""
    proxies = getproxies()
    if proxies.get("https") or proxies.get("all"):
        return {}  # Google sees the proxy's address, and a mount would bypass the proxy.
    return {f"https://{GEMINI_HOST}": GeminiTransport(**options)}


def gemini_client_options(url: str) -> dict[str, Any]:
    """Extra ``httpx.AsyncClient`` arguments for a client that calls *url*."""
    if (urlsplit(url).hostname or "") != GEMINI_HOST:
        return {}
    mounts = gemini_mounts()
    return {"mounts": mounts} if mounts else {}
