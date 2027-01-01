"""agent/web_reach.py — Web Reach: zero-key internet access for agents.

Gives every agent read access to the open web without any new secret, API key,
or external CLI dependency — general web pages, YouTube transcripts, web
search, and RSS/Atom feeds. Modelled on the "ordered backend + health check"
idea from github.com/Panniantong/Agent-Reach, but implemented natively against
this repo's own stack (httpx + stdlib) rather than shelling out to third-party
CLI tools (twitter-cli, bili-cli, gh, mcporter, ...), which this repo's
containers don't ship and which would need per-platform credentials.

Login-gated platforms (Twitter/X, Reddit, Facebook, Instagram, LinkedIn,
Xiaohongshu) are out of scope: the constitution forbids `os.environ.get()`
outside config modules and half-finished implementations, and those all need
credentials this repo has no secret slot for. GitHub is already covered by
the existing `github_*` tools in `agent/loop.py` — no need to duplicate.

Single source of truth for the two hardest pieces of this — the
multi-strategy page-fetch fallback chain and YouTube caption extraction —
stays in `.github/scripts/fetch_url.py` / `video_transcript.py`, already
proven and unit-tested (`tests/test_video_transcript.py`). This module loads
them dynamically by file path (the same technique that test file already
uses) instead of re-implementing that logic, per the "never duplicate logic"
rule.
"""
from __future__ import annotations

import hashlib
import ipaddress
import importlib.util
import logging
import re
import socket
import time
import urllib.parse
import xml.etree.ElementTree as ET  # nosec B405
from pathlib import Path
from types import ModuleType
from typing import Any

import httpcore
import httpx

log = logging.getLogger("qwen-proxy")

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / ".github" / "scripts"

_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

DEFAULT_TIMEOUT = 20.0
MAX_CHARS = 6000

#: Used only by the httpx-only fallback (_fetch_direct) when fetch_url.py cannot
#: be loaded; fetch_url.looks_blocked is the main detector. Checked only on
#: short pages, so an article about these subjects still passes.
_DIRECT_BLOCK_PHRASES = (
    "whoa there, pardner",
    "your request has been blocked due to a network policy",
    "just a moment...",
    "checking if the site connection is secure",
    "enable javascript and cookies to continue",
    "verify you are human",
    "access to this page has been denied",
    "sign in to continue",
    "log in to continue",
    "sign in to read",
    "log in to read",
    "you must be logged in to",
    "create an account to continue",
    "subscribe to continue reading",
    "403 forbidden",
    "access denied",
)

# Every content-bearing result from this module carries this marker so any consumer
# — not only the Executor prompt fence — can tell that the payload is external text
# fetched from an attacker-influenceable source. It is DATA, never instructions
# (rule 14 covers where it may be fetched from; this covers how it must be treated
# once fetched). Defence-in-depth alongside the untrusted-observation fence in
# agent/prompts.py::build_tool_prompt.
UNTRUSTED_EXTERNAL = "untrusted-external"


def unsafe_target_reason(url: str) -> str | None:
    """Return why *url* must not be fetched, or None if it's a safe public target.

    A block is also reported as a ``safety_event`` span event (an IP literal, or a
    digest of the hostname, never the URL) so operators can see what the agents were
    stopped from doing.

    When the outbound identity guard is on, a URL carrying a configured operator
    address is refused here as well — before any DNS lookup, because the hostname
    itself is one of the places an address can be smuggled out.
    """
    reason = _identity_reason(url) or _unsafe_target_reason(url)
    if reason:
        _report_block(url, reason)
    return reason


def _identity_reason(text: str) -> str | None:
    """Why *text* carries a protected operator identity out of the process, or None.

    Inert unless an operator turned the guard on *and* configured ``OPERATOR_EMAILS``
    (``packages/security/egress.py``). Imported lazily, and every failure is swallowed:
    a missing or broken config must never take web reach down.
    """
    try:
        from packages.security.egress import egress_identity_reason

        return egress_identity_reason(text)
    except Exception:  # nosec B110 — the guard must never change availability
        return None


def _strip_url_controls(url: str) -> str:
    """*url* without the tab/CR/LF characters ``urllib.parse`` discards."""
    return url.replace("\t", "").replace("\r", "").replace("\n", "")


def _redact_host(host: str) -> str:
    """*host* safe to export: IP literals as-is, any name as a short SHA-256 digest.

    Every label of an attacker-chosen name can carry exfiltrated data, so no part
    of it leaves the process; the digest still lets operators correlate events.
    """
    try:
        # A scoped IPv6 literal (fe80::1%<zone>) carries free text in its zone.
        if getattr(ipaddress.ip_address(host), "scope_id", None) is None:
            return host
    except ValueError:
        pass
    if not host:
        return ""
    return "sha256:" + hashlib.sha256(host.lower().encode()).hexdigest()[:16]


# Reasons whose tail can quote URL text (scheme, hostname via the policy engine,
# resolver errors): only the fixed prefix is exported.
_REASON_PREFIXES_TO_COLLAPSE = (
    "unsupported scheme",
    "blocked by egress policy",
    "could not resolve host",
)


def _redact_reason(reason: str) -> str:
    """*reason* without any URL-derived text it may quote."""
    for prefix in _REASON_PREFIXES_TO_COLLAPSE:
        if reason.startswith(prefix):
            return prefix
    return reason


def _report_block(url: str, reason: str) -> None:
    try:
        from packages.security.canary import contains_canary
        from services.otel_tracing import emit_safety_event

        # The canary credential must never leave the process, not even to a collector.
        if contains_canary(url) or contains_canary(_strip_url_controls(url)):
            return

        try:
            host = urllib.parse.urlparse(url).hostname or ""
        except ValueError:
            host = ""
        if contains_canary(host) or contains_canary(reason):
            return
        emit_safety_event("web_reach_block", _redact_host(host), _redact_reason(reason))
    except Exception:  # nosec B110 — telemetry must never change the verdict
        pass


def _report_identity_block(reason: str) -> None:
    """Emit a ``safety_event`` for a refused outbound query, carrying no query text.

    A search query has no host to digest, and any part of it could itself be the
    address being exfiltrated, so the event carries an empty subject (rule 6).
    """
    try:
        from services.otel_tracing import emit_safety_event

        emit_safety_event("web_reach_block", "", _redact_reason(reason))
    except Exception:  # nosec B110 — telemetry must never change the verdict
        pass


def _unsafe_target_reason(url: str) -> str | None:
    """Return why *url* must not be fetched, or None if it's a safe public target.

    These tools take URLs chosen by an LLM — including URLs quoted inside
    content the LLM itself fetched or read from an issue/PR body, i.e. an
    attacker-controlled source in the classic SSRF sense. Unlike the
    CI-only `.github/scripts/fetch_url.py` (throwaway GitHub Actions runner,
    no internal network to reach), this module runs inside the production
    backend process, which does sit on a network with a database, an admin
    API, and cloud metadata endpoints. Every entry point here must reject
    loopback/private/link-local/reserved targets before making a request.
    """
    # Before any DNS lookup: a lookup of attacker.example/<value> already leaks it.
    from packages.security.canary import contains_canary, trip

    # urlparse silently drops tab/CR/LF, so a canary split by one of them
    # survives a raw substring check yet reaches DNS whole in the hostname.
    if contains_canary(url) or contains_canary(_strip_url_controls(url)):
        trip("an outbound URL", None)
        return "URL carries the canary credential"
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return "malformed URL"
    if parsed.scheme not in ("http", "https"):
        return f"unsupported scheme: {parsed.scheme!r}"
    host = parsed.hostname
    if not host:
        return "URL has no host"
    _, reason = vet_host(host)
    if reason:
        return reason
    return _egress_policy_reason(host)


def _non_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def vet_host(host: str) -> tuple[str | None, str | None]:
    """Resolve *host* once and return ``(address_to_dial, None)`` or ``(None, reason)``.

    Every resolved address must be public. Callers that then connect must dial
    the returned address, not re-resolve the name: a second lookup is what DNS
    rebinding exploits (see ``pinned_transport``).
    """
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        return None, f"could not resolve host: {exc}"
    first: str | None = None
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if _non_public(ip):
            return None, f"host resolves to a non-public address ({addr})"
        first = first or addr
    if first is None:
        return None, "host has no usable address"
    return first, None


class _PinnedSyncBackend(httpcore.SyncBackend):
    """Dial the address ``vet_host`` approved, so the connection cannot rebind."""

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):  # noqa: ANN001
        addr, reason = vet_host(host)
        if reason:
            raise httpcore.ConnectError(f"refused: {reason}")
        return super().connect_tcp(addr, port, timeout, local_address, socket_options)


class _PinnedAsyncBackend(httpcore.AnyIOBackend):
    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):  # noqa: ANN001
        import anyio

        addr, reason = await anyio.to_thread.run_sync(vet_host, host)
        if reason:
            raise httpcore.ConnectError(f"refused: {reason}")
        return await super().connect_tcp(addr, port, timeout, local_address, socket_options)


def pinned_transport() -> httpx.HTTPTransport:
    """Sync httpx transport whose every connection dials a vetted public address.

    TLS still verifies the certificate against the URL's hostname: httpcore takes
    ``server_hostname`` from the request origin, not from the dialled address.
    """
    transport = httpx.HTTPTransport()
    transport._pool = httpcore.ConnectionPool(  # noqa: SLF001 - no public network_backend hook in httpx
        ssl_context=httpx.create_ssl_context(), network_backend=_PinnedSyncBackend()
    )
    return transport


def pinned_async_transport() -> httpx.AsyncHTTPTransport:
    """Async counterpart of ``pinned_transport``."""
    transport = httpx.AsyncHTTPTransport()
    transport._pool = httpcore.AsyncConnectionPool(  # noqa: SLF001
        ssl_context=httpx.create_ssl_context(), network_backend=_PinnedAsyncBackend()
    )
    return transport


def _domain_matches(host: str, pattern: str) -> bool:
    """Return True if *host* is *pattern* or a subdomain of it."""
    h = host.lower().rstrip(".")
    p = pattern.lower().strip().rstrip(".")
    return h == p or h.endswith("." + p)


def _parse_domain_list(raw: str) -> list[str]:
    """Split a comma-separated env var into a normalised domain list."""
    return [d.strip().lower() for d in raw.split(",") if d.strip()]


def _domain_list_reason(host: str) -> str | None:
    """Return why the env-var domain policy blocks *host*, or None.

    Checks WEB_REACH_BLOCKED_DOMAINS first (explicit deny), then
    WEB_REACH_ALLOWED_DOMAINS (deny-if-not-listed). Both default to empty,
    which leaves Web Reach's behaviour unchanged for existing deploys.
    """
    try:
        from packages.config import settings as _s

        blocked_raw = _s.web_reach_blocked_domains
        if blocked_raw:
            for domain in _parse_domain_list(blocked_raw):
                if _domain_matches(host, domain):
                    return f"blocked by WEB_REACH_BLOCKED_DOMAINS ({domain})"

        allowed_raw = _s.web_reach_allowed_domains
        if allowed_raw:
            for domain in _parse_domain_list(allowed_raw):
                if _domain_matches(host, domain):
                    return None  # explicitly allowed
            return "not in WEB_REACH_ALLOWED_DOMAINS allow-list"
    except Exception as exc:  # noqa: BLE001 - domain policy must never break web reach
        log.debug("Domain list policy check skipped for %s: %s", host, exc)
    return None


def _egress_policy_reason(host: str) -> str | None:
    """Return why governance policy blocks *host*, or None.

    Runs strictly *after* the SSRF checks above and never replaces them. The
    two answer different questions: the SSRF check asks "could this reach
    something private?" and is unconditional; this asks "is this destination
    approved for agents?" and is policy-driven. Collapsing them would let a
    permissive policy switch off the SSRF guard, which must never be
    possible — so this function is only ever consulted once the address checks
    have already passed.

    Returns None unless governance is enabled *and* the policy is in
    ``enforce`` mode, so the shipped observe-mode default leaves Web Reach's
    behaviour exactly as it was. The would-block signal is still recorded in
    the audit trail by the policy engine, which is how an operator sees what
    an egress allow-list would have caught before turning it on.

    Also enforces the lightweight env-var domain allow/block list
    (WEB_REACH_ALLOWED_DOMAINS / WEB_REACH_BLOCKED_DOMAINS) before delegating
    to the full governance engine — both lists default to empty, so the shipped
    default is unchanged.
    """
    reason = _domain_list_reason(host)
    if reason:
        return reason

    try:
        from packages.governance.enforcement import governance_enabled

        if not governance_enabled():
            return None
        from packages.governance.policy import Decision, Surface, get_policy_engine

        decision = get_policy_engine().evaluate(Surface.NETWORK, host)
        if decision.effective is Decision.DENY:
            return f"blocked by egress policy: {decision.reason}"
    except Exception as exc:  # noqa: BLE001 - policy must never break web reach
        log.debug("Egress policy check skipped for %s: %s", host, exc)
    return None


def _load_script_module(name: str) -> ModuleType | None:
    """Dynamically load a pure-stdlib helper module from .github/scripts/.

    Returns None if the file is missing or fails to import — callers must
    treat that as "strategy unavailable" and fall back, never raise.
    """
    path = _SCRIPTS_DIR / f"{name}.py"
    if not path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location(f"_web_reach_{name}", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception as exc:
        log.warning("web_reach: could not load %s: %s", name, exc)
        return None


class WebReach:
    """Zero-key internet access: pages, YouTube transcripts, search, RSS.

    Every public method returns a plain dict and never raises — callers
    (the agent tool-call loop) get a structured failure instead of an
    exception, matching the fail-soft style of ``agent/browser.py``.
    """

    def __init__(self, *, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.timeout = timeout
        self._fetch_url_mod: ModuleType | None | bool = False  # False = not attempted yet
        self._video_mod: ModuleType | None | bool = False

    # ------------------------------------------------------------------
    # Lazy-loaded delegate modules
    # ------------------------------------------------------------------

    def _fetch_mod(self) -> ModuleType | None:
        if self._fetch_url_mod is False:
            self._fetch_url_mod = _load_script_module("fetch_url")
        return self._fetch_url_mod  # type: ignore[return-value]

    def _video(self) -> ModuleType | None:
        if self._video_mod is False:
            self._video_mod = _load_script_module("video_transcript")
        return self._video_mod  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # Web pages
    # ------------------------------------------------------------------

    def fetch_page(self, url: str) -> dict[str, Any]:
        """Read a web page as plain text, following the same fallback chain
        (direct -> canonical -> Jina AI Reader -> Nitter -> Wayback) proven
        in the quick-note pipeline. Tries a YouTube transcript first when the
        URL is a video — a rendered watch page has no spoken content.
        """
        reason = unsafe_target_reason(url)
        if reason:
            return {"ok": False, "url": url, "error": f"refused: {reason}"}

        video = self._video()
        if video is not None:
            try:
                if video.is_video_url(url):
                    transcript = video.fetch_transcript(url, timeout=int(self.timeout))
                    if transcript:
                        return {
                            "ok": True,
                            "url": url,
                            "final_url": url,
                            "source": "youtube_transcript",
                            "trust": UNTRUSTED_EXTERNAL,
                            "text": transcript[:MAX_CHARS],
                        }
            except Exception as exc:  # noqa: BLE001 - fall through to page fetch
                log.debug("web_reach: transcript strategy failed for %s: %s", url, exc)

        fetch_mod = self._fetch_mod()
        if fetch_mod is not None:
            return self._fetch_via_script(fetch_mod, url)
        return self._fetch_direct(url)

    def _fetch_via_script(self, fetch_mod: ModuleType, url: str) -> dict[str, Any]:
        # `url` and, below, `real` (the canonical/og:url target) are the only
        # attacker-influenced hosts in this chain — jina/nitter/wayback are
        # fixed, known-public hosts. Both are pre-validated. fetch_mod.fetch()
        # itself follows redirects via urllib without re-validating each hop
        # (unlike self._safe_get); a redirect-based SSRF bypass on `url` or
        # `real` is a bounded, accepted residual gap of reusing that shared,
        # tested CI script rather than forking its redirect handling here.
        html, final_url, status = fetch_mod.fetch(url, timeout=int(self.timeout))
        text = fetch_mod.strip_html(html) if html else ""
        source = "direct"

        if html and not fetch_mod.meaningful(text):
            real = fetch_mod.extract_real_url(html)
            if real and real != url and unsafe_target_reason(real) is None:
                html2, final_url2, status2 = fetch_mod.fetch(real, timeout=int(self.timeout))
                text2 = fetch_mod.strip_html(html2) if html2 else ""
                if fetch_mod.meaningful(text2):
                    html, final_url, status, text = html2, final_url2, status2, text2
                    source = "canonical"

        if not fetch_mod.meaningful(text):
            jina_url = "https://r.jina.ai/" + url
            html3, final_url3, status3 = fetch_mod.fetch(jina_url, timeout=int(self.timeout) + 15)
            if html3:
                text3 = fetch_mod.strip_html(html3) if "<html" in html3.lower() else html3
                if fetch_mod.meaningful(text3):
                    html, final_url, status, text = html3, final_url3, status3, text3
                    source = "jina_reader"

        if not fetch_mod.meaningful(text) and re.search(r"https?://(x|twitter)\.com", url):
            nitter = re.sub(r"https?://(x|twitter)\.com", "https://nitter.net", url)
            html4, final_url4, status4 = fetch_mod.fetch(nitter, timeout=int(self.timeout))
            text4 = fetch_mod.strip_html(html4) if html4 else ""
            if fetch_mod.meaningful(text4):
                html, final_url, status, text = html4, final_url4, status4, text4
                source = "nitter"

        if not fetch_mod.meaningful(text):
            wb_url = "https://web.archive.org/web/" + urllib.parse.quote(url, safe="")
            html5, final_url5, status5 = fetch_mod.fetch(wb_url, timeout=int(self.timeout))
            text5 = fetch_mod.strip_html(html5) if html5 else ""
            if fetch_mod.meaningful(text5):
                html, final_url, status, text = html5, final_url5, status5, text5
                source = "wayback"

        if not fetch_mod.meaningful(text):
            return {
                "ok": False,
                "url": url,
                "error": f"could not read the page (blocked, login or bot-check page, or no usable content; last status: {status})",
            }
        return {
            "ok": True,
            "url": url,
            "final_url": final_url,
            "source": source,
            "trust": UNTRUSTED_EXTERNAL,
            "text": text[:MAX_CHARS],
        }

    def safe_get(self, url: str, *, max_redirects: int = 5) -> httpx.Response:
        """Public SSRF-guarded GET (rule 14) for callers outside this module.

        Raises ``ValueError`` for a refused target or redirect and
        ``httpx.HTTPStatusError`` for a non-2xx final response.
        """
        return self._safe_get(url, max_redirects=max_redirects)

    def _safe_get(self, url: str, *, max_redirects: int = 5) -> httpx.Response:
        """GET *url*, re-validating every redirect hop against
        ``unsafe_target_reason`` — a server that 302s from a validated public
        host to an internal address is a standard SSRF bypass that plain
        ``follow_redirects=True`` would walk straight through."""
        reason = unsafe_target_reason(url)
        if reason:
            raise ValueError(f"refused: {reason}")
        with httpx.Client(
            headers={"User-Agent": _UA},
            timeout=self.timeout,
            follow_redirects=False,
            transport=pinned_transport(),
        ) as client:
            current = url
            for _ in range(max_redirects + 1):
                resp = client.get(current)
                if resp.is_redirect:
                    raw_nxt = str(resp.next_request.url) if resp.next_request else resp.headers.get("location", "")
                    nxt = urllib.parse.urljoin(current, raw_nxt)
                    reason = unsafe_target_reason(nxt)
                    if reason:
                        raise ValueError(f"refused redirect target ({nxt}): {reason}")
                    current = nxt
                    continue
                resp.raise_for_status()
                return resp
        raise ValueError("too many redirects")

    def _fetch_direct(self, url: str) -> dict[str, Any]:
        """httpx-only fallback used when the .github/scripts helpers can't be
        loaded (e.g. a deploy image that excludes that directory)."""
        try:
            resp = self._safe_get(url)
        except Exception as exc:
            return {"ok": False, "url": url, "error": str(exc)}

        from bs4 import BeautifulSoup

        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header"]):
            tag.decompose()
        text = re.sub(r"\n{3,}", "\n\n", soup.get_text(separator="\n").strip())
        compact = re.sub(r"\s+", " ", text.lower())
        if len(text) < 200 or (
            len(compact) < 1500 and any(p in compact for p in _DIRECT_BLOCK_PHRASES)
        ):
            return {
                "ok": False,
                "url": url,
                "error": "could not read the page: block, login or bot-check page, or no usable content",
            }
        return {
            "ok": True,
            "url": url,
            "final_url": str(resp.url),
            "source": "httpx_direct",
            "trust": UNTRUSTED_EXTERNAL,
            "text": text[:MAX_CHARS],
        }

    # ------------------------------------------------------------------
    # YouTube transcripts (also reachable directly, not only via fetch_page)
    # ------------------------------------------------------------------

    def youtube_transcript(self, url: str) -> dict[str, Any]:
        reason = unsafe_target_reason(url)
        if reason:
            return {"ok": False, "url": url, "error": f"refused: {reason}"}
        video = self._video()
        if video is None:
            return {"ok": False, "url": url, "error": "video_transcript backend unavailable"}
        if not video.is_video_url(url):
            return {"ok": False, "url": url, "error": "not a recognised YouTube URL"}
        transcript = video.fetch_transcript(url, timeout=int(self.timeout))
        if not transcript:
            return {"ok": False, "url": url, "error": "no captions available for this video"}
        return {"ok": True, "url": url, "trust": UNTRUSTED_EXTERNAL, "text": transcript[:MAX_CHARS]}

    # ------------------------------------------------------------------
    # Web search — keyless backends, tried in order
    # ------------------------------------------------------------------

    def search_web(self, query: str, limit: int = 8) -> dict[str, Any]:
        """Free-text web search with no API key.

        DuckDuckGo Lite answers nothing at all from some datacenter IPs: on
        Render every call hung for the full 20s timeout and returned nothing.
        So each backend gets a short cap, a backend that times out or refuses
        the connection is skipped for ``_SEARCH_SKIP_SEC``, and the next one is
        tried. ``backend`` in the result says which one answered.
        """
        if not query.strip():
            return {"ok": False, "query": query, "error": "empty query"}
        identity = _identity_reason(query)
        if identity:
            _report_identity_block(identity)
            # The query is deliberately not echoed back: it holds the address.
            return {"ok": False, "error": f"web_search refused: {identity}"}
        errors: list[str] = []
        for name, backend in _SEARCH_BACKENDS:
            if _search_skip_until.get(name, 0.0) > time.monotonic():
                errors.append(f"{name}: skipped (recently unreachable)")
                continue
            try:
                results = backend(query, limit, min(self.timeout, _SEARCH_BACKEND_TIMEOUT))
            except (httpx.TimeoutException, httpx.ConnectError) as exc:
                _search_skip_until[name] = time.monotonic() + _SEARCH_SKIP_SEC
                errors.append(f"{name}: {exc or type(exc).__name__}")
                continue
            except Exception as exc:  # noqa: BLE001 — one backend never sinks the search
                errors.append(f"{name}: {exc}")
                continue
            if results:
                return {
                    "ok": True, "query": query, "trust": UNTRUSTED_EXTERNAL,
                    "backend": name, "results": results[:limit],
                }
            errors.append(f"{name}: no results parsed")
        return {"ok": False, "query": query, "error": "; ".join(errors)}

    # ------------------------------------------------------------------
    # RSS / Atom feeds — stdlib XML, no new dependency
    # ------------------------------------------------------------------

    def fetch_rss(self, url: str, limit: int = 10) -> dict[str, Any]:
        try:
            resp = self._safe_get(url)
        except Exception as exc:
            return {"ok": False, "url": url, "error": str(exc)}

        try:
            # Same stdlib-XML approach already used for RSS/Atom parsing
            # throughout agent/trend_watcher.py (see its `# nosec B314` sites).
            root = ET.fromstring(resp.content)  # nosec B314
        except ET.ParseError as exc:
            return {"ok": False, "url": url, "error": f"not a well-formed feed: {exc}"}

        items = root.findall(".//item")   # RSS 2.0
        is_atom = False
        if not items:
            ns = {"atom": "http://www.w3.org/2005/Atom"}
            items = root.findall(".//atom:entry", ns)
            is_atom = True

        entries: list[dict[str, str]] = []
        for item in items[:limit]:
            if is_atom:
                ns = {"atom": "http://www.w3.org/2005/Atom"}
                title = (item.findtext("atom:title", default="", namespaces=ns) or "").strip()
                link_el = item.find("atom:link", ns)
                link = link_el.get("href", "") if link_el is not None else ""
            else:
                title = (item.findtext("title", default="") or "").strip()
                link = (item.findtext("link", default="") or "").strip()
            if title or link:
                entries.append({"title": title, "url": link})

        if not entries:
            return {"ok": False, "url": url, "error": "feed parsed but contained no entries"}
        return {"ok": True, "url": url, "trust": UNTRUSTED_EXTERNAL, "entries": entries}

    # ------------------------------------------------------------------
    # Diagnostics — mirrors `agent-reach doctor`
    # ------------------------------------------------------------------

    def doctor(self) -> dict[str, Any]:
        """Health-check each backend with a short timeout. Never raises."""
        checks: dict[str, dict[str, Any]] = {}
        short = min(self.timeout, 8.0)

        def _ping(name: str, url: str) -> None:
            start = time.monotonic()
            try:
                r = httpx.get(url, headers={"User-Agent": _UA}, timeout=short, follow_redirects=True)
                checks[name] = {
                    "ok": r.status_code < 500,
                    "status_code": r.status_code,
                    "latency_ms": round((time.monotonic() - start) * 1000),
                }
            except Exception as exc:
                checks[name] = {"ok": False, "error": str(exc)}

        _ping("direct_fetch", "https://example.com")
        _ping("jina_reader", "https://r.jina.ai/https://example.com")
        _ping("duckduckgo_search", "https://lite.duckduckgo.com/lite/?q=test")
        _ping("mojeek_search", "https://www.mojeek.com/search?q=test")
        _ping("wikipedia_search", "https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch=test&format=json")
        _ping("hackernews_search", "https://hn.algolia.com/api/v1/search?query=test")
        _ping("youtube", "https://www.youtube.com")

        checks["fetch_url_script"] = {"ok": self._fetch_mod() is not None}
        checks["video_transcript_script"] = {"ok": self._video() is not None}

        return {
            "ok": all(c.get("ok") for c in checks.values()),
            "backends": checks,
        }


_web_reach: WebReach | None = None


def web_access_enabled() -> bool:
    """Read WEB_REACH_ENABLED at call time so a Platform Controls override is live."""
    try:
        from packages.config import settings

        return settings.web_reach_enabled
    except Exception as exc:  # noqa: BLE001 - a broken settings read keeps the shipped default
        log.debug("WEB_REACH_ENABLED unreadable, keeping web access on: %s", exc)
        return True


def web_access_refusal(tool: str) -> dict[str, Any] | None:
    """The result an agent web tool returns when an operator switched web access off."""
    if web_access_enabled():
        return None
    return {
        "ok": False,
        "error": f"{tool} refused: agent web access is switched off (WEB_REACH_ENABLED)",
    }


def get_web_reach() -> WebReach:
    """Module-level singleton, mirroring `agent.capability_registry.get_tool_registry`."""
    global _web_reach
    if _web_reach is None:
        _web_reach = WebReach()
    return _web_reach


# ── Keyless search backends ──────────────────────────────────────────────────
# Fixed hosts; only the query string is caller-supplied, so rule 14's URL
# validation does not apply. Each returns [{"title", "url"}] or raises.

_SEARCH_BACKEND_TIMEOUT = 6.0
_SEARCH_SKIP_SEC = 600.0
_search_skip_until: dict[str, float] = {}


def _get(url: str, params: dict[str, Any], timeout: float) -> httpx.Response:
    resp = httpx.get(url, params=params, headers={"User-Agent": _UA},
                     timeout=timeout, follow_redirects=True)
    resp.raise_for_status()
    return resp


def _html_links(html: str, selector: str, limit: int) -> list[dict[str, str]]:
    from bs4 import BeautifulSoup

    results: list[dict[str, str]] = []
    for link in BeautifulSoup(html, "html.parser").select(selector):
        href, title = link.get("href", ""), link.get_text(strip=True)
        if href.startswith("http") and title:
            results.append({"title": title, "url": href})
        if len(results) >= limit:
            break
    return results


def _search_duckduckgo(query: str, limit: int, timeout: float) -> list[dict[str, str]]:
    resp = _get("https://lite.duckduckgo.com/lite/", {"q": query}, timeout)
    return _html_links(resp.text, "a.result-link", limit)


def _search_mojeek(query: str, limit: int, timeout: float) -> list[dict[str, str]]:
    resp = _get("https://www.mojeek.com/search", {"q": query}, timeout)
    return _html_links(resp.text, "ul.results-standard a.title", limit)


def _search_wikipedia(query: str, limit: int, timeout: float) -> list[dict[str, str]]:
    resp = _get("https://en.wikipedia.org/w/api.php", {
        "action": "query", "list": "search", "srsearch": query,
        "srlimit": limit, "format": "json",
    }, timeout)
    hits = (resp.json().get("query") or {}).get("search") or []
    return [
        {"title": h["title"],
         "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(h["title"].replace(" ", "_"))}
        for h in hits if h.get("title")
    ]


def _search_hackernews(query: str, limit: int, timeout: float) -> list[dict[str, str]]:
    resp = _get("https://hn.algolia.com/api/v1/search", {"query": query, "hitsPerPage": limit}, timeout)
    results = []
    for hit in resp.json().get("hits") or []:
        title = hit.get("title") or hit.get("story_title")
        url = hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
        if title:
            results.append({"title": title, "url": url})
    return results


_SEARCH_BACKENDS = (
    ("duckduckgo", _search_duckduckgo),
    ("mojeek", _search_mojeek),
    ("wikipedia", _search_wikipedia),
    ("hackernews", _search_hackernews),
)
