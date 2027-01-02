"""agent/browser.py — Browser Automation

Controls a real browser via Playwright so the agent can interact with
dynamic web pages: click buttons, fill forms, take screenshots, and read
rendered content — not just fetch raw HTML.

Two backends, chosen automatically:

  * **Browserbase (remote, low-RAM)** — when ``BROWSERBASE_API_KEY`` is set,
    the browser runs in Browserbase's cloud and this process only connects to
    it over CDP. No local Chromium is launched, so the backend never pays the
    ~400MB resident cost of a browser and does not need the browser binaries
    installed in its image. This is the default whenever a key is present.
  * **Local Chromium** — the fallback when there is no Browserbase key. Needs
    ``pip install playwright && playwright install chromium`` in the image.

Gated by ``BROWSER_AUTOMATION_ENABLED``. When disabled, or when Playwright is
not importable, the session runs in *stub mode*: every action returns a failed
result with a clear hint rather than raising.

Navigation targets are LLM-chosen (classic SSRF surface), so every URL is
screened with ``agent.web_reach.unsafe_target_reason`` before the browser is
pointed at it — rule 14.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from packages.config import settings

log = logging.getLogger("qwen-browser")

_INSTALL_HINT = (
    "Browser automation is unavailable. Set BROWSER_AUTOMATION_ENABLED=true and "
    "either provide BROWSERBASE_API_KEY (remote, low-RAM) or install a local "
    "browser (pip install playwright && playwright install chromium)."
)


@dataclass
class BrowserAction:
    action: str
    args: dict[str, Any] = field(default_factory=dict)
    result: str = ""
    success: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "args": self.args,
            "result": self.result,
            "success": self.success,
        }


@dataclass
class PageState:
    url: str
    title: str
    content_preview: str   # first 500 chars of visible text

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": self.title,
            "content_preview": self.content_preview,
        }


class BrowserSession:
    """Async Playwright browser session.

    Usage::

        session = BrowserSession()
        await session.start()
        await session.navigate("https://example.com")
        await session.screenshot("/tmp/screen.png")
        state = await session.get_state()
        await session.stop()
    """

    def __init__(self, *, cdp_url: str | None = None, enabled: bool | None = None) -> None:
        self._page: Any = None
        self._browser: Any = None
        self._pw: Any = None
        # An explicit CDP URL (e.g. a benchmark's Browser Use browser) skips the
        # Browserbase settings; otherwise the built-in Browserbase path applies.
        self._cdp_url: str = cdp_url or ""
        # A Browserbase account out of free minutes (HTTP 402) is quarantined, and
        # the image's local Chromium serves until the quarantine ends.
        self._remote: bool = bool(self._cdp_url) or (
            settings.browserbase_configured and not browserbase_quarantined()
        )
        self._enabled: bool = settings.browser_automation_enabled if enabled is None else enabled
        self._available = self._check_available()

    # ------------------------------------------------------------------
    # Capability check
    # ------------------------------------------------------------------

    def _check_available(self) -> bool:
        if not self._enabled:
            log.info(
                "Browser automation disabled (set BROWSER_AUTOMATION_ENABLED=true to enable)"
            )
            return False
        try:
            import importlib.util

            if importlib.util.find_spec("playwright") is None:
                log.info("playwright not installed — BrowserSession running in stub mode")
                return False
        except Exception:  # noqa: BLE001 - detection must never raise
            return False
        return True

    @property
    def available(self) -> bool:
        """True if browser automation is enabled and Playwright is importable."""
        return self._available

    @property
    def backend(self) -> str:
        """Which backend a start() would use: 'browserbase', 'local', or 'stub'."""
        if not self._available:
            return "stub"
        return "browserbase" if self._remote else "local"

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self, *, headless: bool = True) -> None:
        if not self._available:
            log.warning(_INSTALL_HINT)
            return
        from playwright.async_api import async_playwright  # type: ignore[import]

        self._pw = await async_playwright().start()
        if self._remote:
            # Connect to the cloud browser over CDP — no local Chromium, so no
            # ~400MB resident browser in this process. The connect URL carries
            # the API key, so it is never logged.
            cdp_url = self._cdp_url or settings.browserbase_connect_url
            self._browser = await self._pw.chromium.connect_over_cdp(cdp_url)
            log.info("Browser session started (remote CDP browser)")
        else:
            self._browser = await self._pw.chromium.launch(
                headless=headless,
                args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
            )
            log.info("Browser session started (local Chromium, headless=%s)", headless)
        self._page = await self._browser.new_page()

    async def stop(self) -> None:
        try:
            if self._browser:
                await self._browser.close()
            if self._pw:
                await self._pw.stop()
        except Exception as exc:  # noqa: BLE001 - teardown is best-effort
            log.warning("Browser session teardown error: %s", exc)
        self._page = self._browser = self._pw = None

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    async def navigate(self, url: str) -> BrowserAction:
        if not self._page:
            return BrowserAction("navigate", {"url": url}, _not_started(), False)
        # Rule 14: an LLM-chosen URL is an SSRF target — screen it before the
        # browser is pointed at it, and re-check where a redirect landed.
        reason = _unsafe_reason(url)
        if reason:
            return BrowserAction("navigate", {"url": url}, f"blocked: {reason}", False)
        try:
            await self._page.goto(url)
            final = self._page.url
            landed = _unsafe_reason(final)
            if landed:
                return BrowserAction(
                    "navigate", {"url": url}, f"blocked after redirect: {landed}", False
                )
            title = await self._page.title()
            return BrowserAction("navigate", {"url": url}, f"Navigated to: {title}")
        except Exception as exc:
            return BrowserAction("navigate", {"url": url}, str(exc), False)

    async def click(self, selector: str) -> BrowserAction:
        if not self._page:
            return BrowserAction("click", {"selector": selector}, _not_started(), False)
        try:
            await self._page.click(selector)
            return BrowserAction("click", {"selector": selector}, "clicked")
        except Exception as exc:
            return BrowserAction("click", {"selector": selector}, str(exc), False)

    async def fill(self, selector: str, value: str) -> BrowserAction:
        if not self._page:
            return BrowserAction("fill", {"selector": selector, "value": value}, _not_started(), False)
        try:
            await self._page.fill(selector, value)
            return BrowserAction("fill", {"selector": selector, "value": value}, "filled")
        except Exception as exc:
            return BrowserAction("fill", {"selector": selector, "value": value}, str(exc), False)

    async def screenshot(self, path: str) -> BrowserAction:
        if not self._page:
            return BrowserAction("screenshot", {"path": path}, _not_started(), False)
        try:
            await self._page.screenshot(path=path)
            return BrowserAction("screenshot", {"path": path}, f"saved to {path}")
        except Exception as exc:
            return BrowserAction("screenshot", {"path": path}, str(exc), False)

    async def evaluate(self, expression: str) -> BrowserAction:
        """Evaluate a JavaScript expression in the page context."""
        if not self._page:
            return BrowserAction("evaluate", {"expression": expression}, _not_started(), False)
        try:
            result = await self._page.evaluate(expression)
            return BrowserAction("evaluate", {"expression": expression}, str(result))
        except Exception as exc:
            return BrowserAction("evaluate", {"expression": expression}, str(exc), False)

    async def get_state(self) -> PageState | None:
        """Return a summary of the current page state."""
        if not self._page:
            return None
        try:
            url = self._page.url
            title = await self._page.title()
            text = await self._page.evaluate("document.body?.innerText || ''")
            return PageState(url=url, title=title, content_preview=str(text)[:500])
        except Exception:
            return None


# ── stateless helper for the agent capability tool ─────────────────────────────


# After the browser fails to start (Browserbase 5xx/403, Chromium crash), skip
# it for this long and serve fetch_url text instead: retrying a dead backend
# on every call burned agent steps until the stuck detector tripped.
BROWSER_COOLDOWN_S = 600.0
_down_until = 0.0
_KEY_RE = re.compile(r"(apiKey=)[^&\s'\"]+", re.IGNORECASE)


def _scrub(text: str) -> str:
    """Strip a Browserbase key from an error message (rule 6)."""
    return _KEY_RE.sub(r"\1***", text)


# Monotonic deadline until which Browserbase is skipped after a funds refusal.
_browserbase_out_until = 0.0


def browserbase_quarantined() -> bool:
    """True while Browserbase is out of the loop for a 402 (plan minutes spent)."""
    return time.monotonic() < _browserbase_out_until


def _quarantine_browserbase(why: str) -> None:
    """Stop dialling Browserbase for the live PROVIDER_FUNDS_QUARANTINE_HOURS window.

    Its 402 "Free plan browser minutes limit reached" does not clear in the 600 s
    start-failure cooldown, so every browse spent ~5 s re-hitting it. Browserbase
    has no durable on/off switch, so a control value of 0 ("until switched on by
    hand" for LLM providers) means 24 h here, and the window resets on deploy.
    """
    global _browserbase_out_until
    from packages.llm.quarantine import quarantine_seconds

    window = quarantine_seconds() or 24 * 3600.0
    _browserbase_out_until = time.monotonic() + window
    log.warning("browse_page: Browserbase needs credits (%s); using the local browser "
                "for %.0fh", why[:160], window / 3600)


def _is_funds_failure(text: str) -> bool:
    from packages.llm.quarantine import is_funds_refusal

    # The CDP error only carries the status inside its text; a bare "402" could
    # be anything, so the body must also name the plan, credit or payment.
    return "402" in text and (is_funds_refusal(400, text) or "free plan" in text.lower())


async def _start(session: "BrowserSession") -> tuple["BrowserSession", str | None]:
    """Start *session*; on a Browserbase 402, quarantine it and start locally.

    Returns ``(session, error)`` — the session that is running (possibly a new,
    local one) and None, or the original session and the scrubbed error.
    """
    try:
        await session.start()
        return session, None
    except Exception as exc:  # noqa: BLE001 - connect/launch failure
        why = _scrub(str(exc))[:300]
    if session.backend != "browserbase" or not _is_funds_failure(why):
        return session, why
    _quarantine_browserbase(why)
    await session.stop()
    local = BrowserSession()
    try:
        await local.start()
        return local, None
    except asyncio.CancelledError:
        # The callers only hold the original session, so nothing else would
        # close whatever the replacement had already launched.
        await asyncio.shield(local.stop())
        raise
    except Exception as exc:  # noqa: BLE001 - local launch failure
        return local, f"browserbase needs credits; local browser failed: {_scrub(str(exc))[:200]}"


def browser_cooling_down() -> bool:
    """True while a recent start failure keeps the browser switched off."""
    return time.monotonic() < _down_until


def _mark_down(reason: str) -> None:
    global _down_until
    _down_until = time.monotonic() + BROWSER_COOLDOWN_S
    log.warning("browse_page: browser unavailable (%s); using fetch_url for %ds",
                reason, int(BROWSER_COOLDOWN_S))


async def _fetch_fallback(url: str, why: str) -> dict[str, Any]:
    """Read *url* with the plain fetch chain when the browser cannot run."""
    from agent.web_reach import get_web_reach

    try:
        res = await asyncio.to_thread(get_web_reach().fetch_page, url)
    except Exception as exc:  # noqa: BLE001 - a tool must never break the loop
        log.warning("browse_page fallback failed for %s: %s", url, exc)
        res = {"ok": False, "url": url, "error": f"fetch failed: {exc}"}
    out = dict(res)
    out["backend"] = "fetch_fallback"
    out["note"] = (
        f"Real browser unavailable ({why}); this is the page's plain text from "
        "fetch_url, so content rendered by JavaScript may be missing."
    )
    return out


async def browse_page(url: str, *, text_limit: int = 4000) -> dict[str, Any]:
    """Open *url* in a real browser, return its rendered text, and close.

    Fail-soft: always returns a dict the model can read — never raises. Uses the
    Browserbase remote browser when configured (no local Chromium), else a local
    headless one. The SSRF screen in :meth:`BrowserSession.navigate` still runs.
    When the browser is off, missing, or failed to start recently, the page is
    read with ``fetch_url`` instead and the result says so.
    """
    session = BrowserSession()
    if not session.available:
        return await _fetch_fallback(url, "browser automation is off or Playwright is missing")
    if browser_cooling_down():
        return await _fetch_fallback(url, "the browser failed to start recently")
    backend = session.backend
    try:
        session, why = await _start(session)
        if why is not None:
            _mark_down(why)
            return await _fetch_fallback(url, f"{backend} failed to start: {why}")
        return await _read_page(session, url, session.backend, text_limit)
    except Exception as exc:  # noqa: BLE001 - a tool must never break the loop
        log.warning("browse_page failed for %s: %s", url, _scrub(str(exc)))
        return {"ok": False, "url": url, "error": _scrub(str(exc)), "backend": backend}
    finally:
        await session.stop()


async def _read_page(session: "BrowserSession", url: str, backend: str, text_limit: int) -> dict[str, Any]:
    nav = await session.navigate(url)
    if not nav.success:
        return {"ok": False, "url": url, "error": nav.result, "backend": backend}
    state = await session.get_state()
    if state is None:
        return {"ok": False, "url": url, "error": "could not read page state", "backend": backend}
    text = state.content_preview
    try:
        full = await session._page.evaluate("document.body?.innerText || ''")  # noqa: SLF001
        text = str(full)[:text_limit]
    except Exception:  # noqa: BLE001 - preview is an acceptable fallback
        pass
    return {"ok": True, "url": state.url, "title": state.title, "text": text, "backend": backend}


# Screenshots are evidence in a verification report, stored in the database:
# JPEG at a laptop viewport keeps one well under a megabyte.
_SHOT_VIEWPORT = {"width": 1280, "height": 800}
MAX_SHOT_BYTES = 1_500_000


async def screenshot_page(url: str) -> dict[str, Any]:
    """Open *url* in the real browser and return a JPEG screenshot.

    Returns ``{ok, url, title, image (bytes), backend}`` or ``{ok: False,
    error}``; never raises. Unlike :func:`browse_page` there is no text
    fallback: a screenshot is proof only if a browser rendered the page.
    """
    session = BrowserSession()
    if not session.available:
        return {"ok": False, "url": url, "error": _INSTALL_HINT, "backend": "stub"}
    if browser_cooling_down():
        return {"ok": False, "url": url, "error": "browser failed to start recently", "backend": session.backend}
    backend = session.backend
    try:
        session, why = await _start(session)
        if why is not None:
            _mark_down(why)
            return {"ok": False, "url": url, "error": f"{backend} failed to start: {why}", "backend": backend}
        return await _capture(session, url, session.backend)
    except Exception as exc:  # noqa: BLE001 - evidence capture must never break the run
        log.warning("screenshot_page failed for %s: %s", url, _scrub(str(exc)))
        return {"ok": False, "url": url, "error": _scrub(str(exc)), "backend": backend}
    finally:
        await session.stop()


async def _capture(session: "BrowserSession", url: str, backend: str) -> dict[str, Any]:
    try:
        await session._page.set_viewport_size(_SHOT_VIEWPORT)  # noqa: SLF001
    except Exception:  # noqa: BLE001 - a remote browser may fix the viewport
        pass
    nav = await session.navigate(url)
    if not nav.success:
        return {"ok": False, "url": url, "error": nav.result, "backend": backend}
    image = await session._page.screenshot(type="jpeg", quality=70, full_page=False)  # noqa: SLF001
    if len(image) > MAX_SHOT_BYTES:
        return {"ok": False, "url": url, "error": "screenshot too large", "backend": backend}
    title = await session._page.title()  # noqa: SLF001
    return {"ok": True, "url": session._page.url, "title": title, "image": image, "backend": backend}  # noqa: SLF001


def _not_started() -> str:
    return "Browser not started. Call await session.start() first."


def _unsafe_reason(url: str) -> str | None:
    """Screen a URL for SSRF. Fails closed — if the guard cannot be imported
    the URL is treated as unsafe, because a browser that skips the SSRF check
    is exactly the hole rule 14 exists to close."""
    try:
        from agent.web_reach import unsafe_target_reason
    except Exception as exc:  # noqa: BLE001 - fail closed, never open
        return f"URL safety check unavailable ({exc})"
    return unsafe_target_reason(url)
