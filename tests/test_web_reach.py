"""Tests for agent/web_reach.py — zero-key internet access for agents."""
from __future__ import annotations

import types

import httpx
import pytest

from agent.capability_registry import ToolRegistry, _register_web_reach_tools
from agent.web_reach import (
    UNTRUSTED_EXTERNAL,
    WebReach,
    _domain_list_reason,
    _domain_matches,
    _parse_domain_list,
    unsafe_target_reason,
)

pytestmark = pytest.mark.usefixtures("hermetic_dns")


# ---------------------------------------------------------------------------
# SSRF guard
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/",  # cloud metadata endpoint
        "http://127.0.0.1:8001/admin",
        "http://localhost/",
        "http://0.0.0.0/",
    ],
)
def test_unsafe_target_reason_blocks_internal_addresses(url: str) -> None:
    assert unsafe_target_reason(url) is not None


def test_unsafe_target_reason_allows_public_https() -> None:
    assert unsafe_target_reason("https://example.com/page") is None


def test_unsafe_target_reason_rejects_bad_scheme() -> None:
    reason = unsafe_target_reason("ftp://example.com/x")
    assert reason is not None and "scheme" in reason


def test_fetch_page_refuses_internal_target_without_network(monkeypatch: pytest.MonkeyPatch) -> None:
    reach = WebReach()

    def _boom(*a, **k):
        raise AssertionError("must not attempt network I/O for a refused target")

    monkeypatch.setattr(httpx, "get", _boom)
    result = reach.fetch_page("http://127.0.0.1:9000/secret")
    assert result["ok"] is False
    assert "refused" in result["error"]


def test_safe_get_rejects_redirect_to_internal_address(monkeypatch: pytest.MonkeyPatch) -> None:
    reach = WebReach()

    class _FakeResponse:
        is_redirect = True
        next_request = types.SimpleNamespace(url="http://127.0.0.1/internal")
        headers: dict = {}

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            return _FakeResponse()

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    with pytest.raises(ValueError, match="redirect target"):
        reach._safe_get("https://example.com/redirector")


# ---------------------------------------------------------------------------
# fetch_page — multi-strategy delegation to .github/scripts/fetch_url.py
# ---------------------------------------------------------------------------

def _fake_fetch_module(*, direct_meaningful: bool, jina_meaningful: bool = False) -> types.ModuleType:
    mod = types.ModuleType("fake_fetch_url")

    def fetch(url, timeout=30):
        if "r.jina.ai" in url:
            return ("<html>jina body long enough " + "x" * 600 + "</html>", url, 200)
        return ("<html>direct body</html>", url, 200)

    def strip_html(html):
        return html.replace("<html>", "").replace("</html>", "")

    def meaningful(text):
        if "jina body" in text:
            return jina_meaningful
        return direct_meaningful

    def extract_real_url(html):
        return None

    mod.fetch = fetch
    mod.strip_html = strip_html
    mod.meaningful = meaningful
    mod.extract_real_url = extract_real_url
    return mod


def _fake_video_module(*, is_video: bool = False, transcript: str = "") -> types.ModuleType:
    mod = types.ModuleType("fake_video_transcript")
    mod.is_video_url = lambda url: is_video
    mod.fetch_transcript = lambda url, timeout=30: transcript
    return mod


def test_fetch_page_succeeds_on_direct_strategy(monkeypatch: pytest.MonkeyPatch) -> None:
    reach = WebReach()
    monkeypatch.setattr(reach, "_video", lambda: _fake_video_module(is_video=False))
    monkeypatch.setattr(reach, "_fetch_mod", lambda: _fake_fetch_module(direct_meaningful=True))

    result = reach.fetch_page("https://example.com/article")
    assert result["ok"] is True
    assert result["source"] == "direct"
    assert "direct body" in result["text"]


def test_fetch_page_falls_back_to_jina_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    reach = WebReach()
    monkeypatch.setattr(reach, "_video", lambda: _fake_video_module(is_video=False))
    monkeypatch.setattr(
        reach, "_fetch_mod", lambda: _fake_fetch_module(direct_meaningful=False, jina_meaningful=True)
    )

    result = reach.fetch_page("https://example.com/spa-page")
    assert result["ok"] is True
    assert result["source"] == "jina_reader"


def test_fetch_page_reports_failure_when_all_strategies_exhausted(monkeypatch: pytest.MonkeyPatch) -> None:
    reach = WebReach()
    monkeypatch.setattr(reach, "_video", lambda: _fake_video_module(is_video=False))
    monkeypatch.setattr(
        reach, "_fetch_mod", lambda: _fake_fetch_module(direct_meaningful=False, jina_meaningful=False)
    )

    result = reach.fetch_page("https://example.com/unreachable")
    assert result["ok"] is False
    assert "error" in result


def test_fetch_page_skips_blocked_direct_page_and_uses_next_strategy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reach = WebReach()
    monkeypatch.setattr(reach, "_video", lambda: _fake_video_module(is_video=False))
    mod = reach._fetch_mod()
    assert mod is not None
    blocked = "<html><body>" + (
        "Whoa there, pardner! Your request has been blocked due to a network policy. " * 10
    ) + "</body></html>"

    def fake_fetch(url, timeout=30):
        if "r.jina.ai" in url:
            return ("Title: Story\n\n" + "Real article prose. " * 60, url, 200)
        return (blocked, url, 200)

    monkeypatch.setattr(mod, "fetch", fake_fetch)
    result = reach.fetch_page("https://www.reddit.com/r/AI_Agents/comments/x/")
    assert result["ok"] is True
    assert result["source"] == "jina_reader"
    assert "pardner" not in result["text"]


def test_fetch_page_reports_a_blocked_page_as_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reach = WebReach()
    monkeypatch.setattr(reach, "_video", lambda: _fake_video_module(is_video=False))
    mod = reach._fetch_mod()
    assert mod is not None
    blocked = "<html><body>" + (
        "Sign in to continue. Create an account to continue. " * 15
    ) + "</body></html>"
    monkeypatch.setattr(mod, "fetch", lambda url, timeout=30: (blocked, url, 200))
    result = reach.fetch_page("https://example.com/login-wall")
    assert result["ok"] is False
    assert "could not read" in result["error"]


def test_fetch_direct_rejects_a_blocked_page(monkeypatch: pytest.MonkeyPatch) -> None:
    reach = WebReach()

    def fake_safe_get(url: str):
        return httpx.Response(
            200,
            text="<html><body><p>Sign in to continue</p></body></html>",
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(reach, "_safe_get", fake_safe_get)
    result = reach._fetch_direct("https://example.com/story")
    assert result["ok"] is False
    assert "could not read" in result["error"]


def test_fetch_page_prefers_youtube_transcript(monkeypatch: pytest.MonkeyPatch) -> None:
    reach = WebReach()
    monkeypatch.setattr(
        reach, "_video", lambda: _fake_video_module(is_video=True, transcript="Title\n\nspoken words here")
    )

    def _boom(*a, **k):
        raise AssertionError("should not fall through to page-fetch strategies")

    monkeypatch.setattr(reach, "_fetch_mod", _boom)

    result = reach.fetch_page("https://www.youtube.com/watch?v=abc123")
    assert result["ok"] is True
    assert result["source"] == "youtube_transcript"
    assert "spoken words" in result["text"]


# ---------------------------------------------------------------------------
# youtube_transcript
# ---------------------------------------------------------------------------

def test_youtube_transcript_rejects_non_youtube_url() -> None:
    reach = WebReach()
    result = reach.youtube_transcript("https://example.com/not-a-video")
    assert result["ok"] is False


def test_youtube_transcript_returns_text(monkeypatch: pytest.MonkeyPatch) -> None:
    reach = WebReach()
    monkeypatch.setattr(
        reach, "_video", lambda: _fake_video_module(is_video=True, transcript="Title\n\ntranscript body")
    )
    result = reach.youtube_transcript("https://youtu.be/abc123")
    assert result["ok"] is True
    assert "transcript body" in result["text"]


# ---------------------------------------------------------------------------
# web_search — DuckDuckGo HTML (mocked, no live network)
# ---------------------------------------------------------------------------

_DDG_HTML = """
<html><body>
<a class="result-link" href="https://example.com/one">Result One</a>
<a class="result-link" href="https://example.com/two">Result Two</a>
</body></html>
"""


def test_search_web_parses_results(monkeypatch: pytest.MonkeyPatch) -> None:
    reach = WebReach()

    def fake_get(url, params=None, headers=None, timeout=None, follow_redirects=None):
        return httpx.Response(200, text=_DDG_HTML, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    result = reach.search_web("autonomous ai agents")
    assert result["ok"] is True
    assert len(result["results"]) == 2
    assert result["results"][0]["url"] == "https://example.com/one"


def test_search_web_rejects_empty_query() -> None:
    reach = WebReach()
    result = reach.search_web("   ")
    assert result["ok"] is False


def test_search_web_reports_failure_on_markup_change(monkeypatch: pytest.MonkeyPatch) -> None:
    reach = WebReach()

    def fake_get(url, params=None, headers=None, timeout=None, follow_redirects=None):
        return httpx.Response(200, text="<html><body>no matching markup</body></html>", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    result = reach.search_web("query with no parseable results")
    assert result["ok"] is False


# ---------------------------------------------------------------------------
# fetch_rss — stdlib XML, RSS 2.0 and Atom
# ---------------------------------------------------------------------------

_RSS2 = """<?xml version="1.0"?>
<rss version="2.0"><channel>
<item><title>Post A</title><link>https://example.com/a</link></item>
<item><title>Post B</title><link>https://example.com/b</link></item>
</channel></rss>
"""

_ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>Entry A</title><link href="https://example.com/entry-a"/></entry>
</feed>
"""


def test_fetch_rss_parses_rss2(monkeypatch: pytest.MonkeyPatch) -> None:
    reach = WebReach()
    monkeypatch.setattr(
        reach, "_safe_get", lambda url: httpx.Response(200, content=_RSS2.encode(), request=httpx.Request("GET", url))
    )
    result = reach.fetch_rss("https://example.com/feed.xml")
    assert result["ok"] is True
    assert len(result["entries"]) == 2
    assert result["entries"][0]["title"] == "Post A"


def test_fetch_rss_parses_atom(monkeypatch: pytest.MonkeyPatch) -> None:
    reach = WebReach()
    monkeypatch.setattr(
        reach, "_safe_get", lambda url: httpx.Response(200, content=_ATOM.encode(), request=httpx.Request("GET", url))
    )
    result = reach.fetch_rss("https://example.com/atom.xml")
    assert result["ok"] is True
    assert result["entries"][0]["url"] == "https://example.com/entry-a"


# ---------------------------------------------------------------------------
# Source-level untrusted-content tagging (defence-in-depth for the #1409 spike)
# ---------------------------------------------------------------------------

def test_every_content_result_is_tagged_untrusted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every content-bearing web-reach success carries trust=untrusted-external at the
    source, so a consumer other than the Executor prompt fence can still tell the
    payload is attacker-influenceable external text."""
    assert UNTRUSTED_EXTERNAL == "untrusted-external"
    reach = WebReach()

    # fetch_page (direct strategy)
    monkeypatch.setattr(reach, "_video", lambda: _fake_video_module(is_video=False))
    monkeypatch.setattr(reach, "_fetch_mod", lambda: _fake_fetch_module(direct_meaningful=True))
    page = reach.fetch_page("https://example.com/article")
    assert page["ok"] is True and page["trust"] == UNTRUSTED_EXTERNAL

    # youtube_transcript
    monkeypatch.setattr(
        reach, "_video", lambda: _fake_video_module(is_video=True, transcript="Title\n\nwords")
    )
    yt = reach.youtube_transcript("https://youtu.be/abc123")
    assert yt["ok"] is True and yt["trust"] == UNTRUSTED_EXTERNAL

    # search_web
    monkeypatch.setattr(
        httpx, "get",
        lambda url, params=None, headers=None, timeout=None, follow_redirects=None:
        httpx.Response(200, text=_DDG_HTML, request=httpx.Request("GET", url)),
    )
    search = reach.search_web("autonomous ai agents")
    assert search["ok"] is True and search["trust"] == UNTRUSTED_EXTERNAL

    # fetch_rss
    monkeypatch.setattr(
        reach, "_safe_get",
        lambda url: httpx.Response(200, content=_RSS2.encode(), request=httpx.Request("GET", url)),
    )
    rss = reach.fetch_rss("https://example.com/feed.xml")
    assert rss["ok"] is True and rss["trust"] == UNTRUSTED_EXTERNAL


def test_error_results_are_not_tagged(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tag marks external content; a refusal/error carries no payload, so no tag —
    consumers must not treat an error dict as trusted-or-untrusted content."""
    reach = WebReach()
    refused = reach.fetch_page("http://127.0.0.1:9000/secret")
    assert refused["ok"] is False
    assert "trust" not in refused


def test_fetch_rss_rejects_malformed_xml(monkeypatch: pytest.MonkeyPatch) -> None:
    reach = WebReach()
    monkeypatch.setattr(
        reach, "_safe_get", lambda url: httpx.Response(200, content=b"not xml at all <<<", request=httpx.Request("GET", url))
    )
    result = reach.fetch_rss("https://example.com/broken.xml")
    assert result["ok"] is False


# ---------------------------------------------------------------------------
# doctor()
# ---------------------------------------------------------------------------

def test_doctor_reports_per_backend_health(monkeypatch: pytest.MonkeyPatch) -> None:
    reach = WebReach()

    def fake_get(url, headers=None, timeout=None, follow_redirects=None, params=None):
        return httpx.Response(200, text="ok", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    report = reach.doctor()
    assert "backends" in report
    assert report["backends"]["direct_fetch"]["ok"] is True
    assert "fetch_url_script" in report["backends"]
    assert "video_transcript_script" in report["backends"]


def test_doctor_never_raises_on_backend_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    reach = WebReach()

    def fake_get(*a, **k):
        raise httpx.ConnectError("simulated network failure")

    monkeypatch.setattr(httpx, "get", fake_get)
    report = reach.doctor()
    assert report["ok"] is False
    pinged = ("direct_fetch", "jina_reader", "duckduckgo_search", "youtube")
    assert all(report["backends"][name]["ok"] is False for name in pinged)
    assert all("error" in report["backends"][name] for name in pinged)


# ---------------------------------------------------------------------------
# Capability-registry wiring — every agent gets these tools automatically
# ---------------------------------------------------------------------------

def test_capability_registry_exposes_web_reach_tools() -> None:
    registry = ToolRegistry()
    _register_web_reach_tools(registry)

    names = {t.name for t in registry.list_all()}
    assert {"fetch_url", "youtube_transcript", "web_search", "fetch_rss"} <= names

    fetch_tool = registry.get("fetch_url")
    assert fetch_tool is not None
    assert "web" in fetch_tool.capabilities
    assert "research" in fetch_tool.capabilities

    web_tools = registry.find_by_capability("web")
    assert {t.name for t in web_tools} >= {"fetch_url", "youtube_transcript", "web_search", "fetch_rss"}


def test_capability_registry_exposes_browse_page_tool() -> None:
    """The interactive-browser capability must be discoverable, or agents can
    never reach a real browser even when one is configured (rule 19)."""
    from agent.capability_registry import _register_browser_tools

    registry = ToolRegistry()
    _register_browser_tools(registry)

    tool = registry.get("browse_page")
    assert tool is not None
    assert "browser" in tool.capabilities
    assert {t.name for t in registry.find_by_capability("browser")} == {"browse_page"}


def test_build_tool_prompt_advertises_browse_page() -> None:
    """Registration is silent — the Executor only calls tools listed in the
    prompt, so browse_page must appear there too (rule 19)."""
    from agent.prompts import build_tool_prompt

    messages = build_tool_prompt(
        goal="inspect", step={"description": "look"}, observations=[], remaining_calls=5
    )
    text = " ".join(m["content"] for m in messages)
    assert "browse_page" in text


async def test_capability_registry_fetch_url_tool_is_callable(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = ToolRegistry()
    _register_web_reach_tools(registry)

    tool = registry.get("fetch_url")
    assert tool is not None
    result = await tool.handler(url="http://127.0.0.1/blocked")
    assert result["ok"] is False
    assert "refused" in result["error"]


# ---------------------------------------------------------------------------
# Domain allow/block list — WEB_REACH_ALLOWED_DOMAINS / WEB_REACH_BLOCKED_DOMAINS
# ---------------------------------------------------------------------------

def test_domain_matches_exact() -> None:
    assert _domain_matches("example.com", "example.com") is True


def test_domain_matches_subdomain() -> None:
    assert _domain_matches("sub.example.com", "example.com") is True
    assert _domain_matches("a.b.example.com", "example.com") is True


def test_domain_matches_does_not_match_suffix() -> None:
    """notexample.com must not match example.com."""
    assert _domain_matches("notexample.com", "example.com") is False


def test_parse_domain_list_normalises() -> None:
    result = _parse_domain_list(" Example.COM , other.io , ")
    assert result == ["example.com", "other.io"]


def test_domain_list_reason_both_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default (empty both lists) must leave all public hosts unrestricted."""
    import packages.config as _cfg
    monkeypatch.setattr(_cfg.settings, "web_reach_blocked_domains", "")
    monkeypatch.setattr(_cfg.settings, "web_reach_allowed_domains", "")
    assert _domain_list_reason("example.com") is None
    assert _domain_list_reason("github.com") is None


def test_domain_list_reason_blocked_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    import packages.config as _cfg
    monkeypatch.setattr(_cfg.settings, "web_reach_blocked_domains", "evil.com")
    monkeypatch.setattr(_cfg.settings, "web_reach_allowed_domains", "")
    reason = _domain_list_reason("evil.com")
    assert reason is not None and "WEB_REACH_BLOCKED_DOMAINS" in reason


def test_domain_list_reason_blocked_subdomain(monkeypatch: pytest.MonkeyPatch) -> None:
    import packages.config as _cfg
    monkeypatch.setattr(_cfg.settings, "web_reach_blocked_domains", "evil.com")
    monkeypatch.setattr(_cfg.settings, "web_reach_allowed_domains", "")
    assert _domain_list_reason("sub.evil.com") is not None


def test_domain_list_reason_blocked_does_not_affect_unlisted(monkeypatch: pytest.MonkeyPatch) -> None:
    import packages.config as _cfg
    monkeypatch.setattr(_cfg.settings, "web_reach_blocked_domains", "evil.com")
    monkeypatch.setattr(_cfg.settings, "web_reach_allowed_domains", "")
    assert _domain_list_reason("safe.com") is None


def test_domain_list_reason_allowed_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    import packages.config as _cfg
    monkeypatch.setattr(_cfg.settings, "web_reach_allowed_domains", "example.com,github.com")
    monkeypatch.setattr(_cfg.settings, "web_reach_blocked_domains", "")
    assert _domain_list_reason("example.com") is None
    assert _domain_list_reason("github.com") is None


def test_domain_list_reason_allowed_subdomain(monkeypatch: pytest.MonkeyPatch) -> None:
    import packages.config as _cfg
    monkeypatch.setattr(_cfg.settings, "web_reach_allowed_domains", "example.com")
    monkeypatch.setattr(_cfg.settings, "web_reach_blocked_domains", "")
    assert _domain_list_reason("docs.example.com") is None


def test_domain_list_reason_allowed_refuses_unlisted(monkeypatch: pytest.MonkeyPatch) -> None:
    import packages.config as _cfg
    monkeypatch.setattr(_cfg.settings, "web_reach_allowed_domains", "example.com")
    monkeypatch.setattr(_cfg.settings, "web_reach_blocked_domains", "")
    reason = _domain_list_reason("unlisted.com")
    assert reason is not None and "WEB_REACH_ALLOWED_DOMAINS" in reason


def test_domain_list_reason_blocked_wins_over_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Blocked list is checked before allowed list — explicit deny beats explicit allow."""
    import packages.config as _cfg
    monkeypatch.setattr(_cfg.settings, "web_reach_allowed_domains", "example.com")
    monkeypatch.setattr(_cfg.settings, "web_reach_blocked_domains", "example.com")
    reason = _domain_list_reason("example.com")
    assert reason is not None and "WEB_REACH_BLOCKED_DOMAINS" in reason


def test_ssrf_guard_not_bypassed_by_allowed_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """SSRF checks run before the domain-list policy — a private host that happens
    to be on the allow list is still refused."""
    import packages.config as _cfg
    monkeypatch.setattr(_cfg.settings, "web_reach_allowed_domains", "localhost,127.0.0.1")
    monkeypatch.setattr(_cfg.settings, "web_reach_blocked_domains", "")
    # unsafe_target_reason resolves via socket; localhost resolves to 127.0.0.1
    # which is loopback — the SSRF check must fire regardless of the allow list.
    reason = unsafe_target_reason("http://localhost/")
    assert reason is not None


def test_fetch_page_refuses_blocked_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    """fetch_page returns ok=False when the target domain is in the blocked list.

    socket.getaddrinfo is mocked to return a public IP so the SSRF guard
    passes (the domain-list check runs after the SSRF check).
    """
    import socket
    import packages.config as _cfg
    monkeypatch.setattr(_cfg.settings, "web_reach_blocked_domains", "denied-target.test")
    monkeypatch.setattr(_cfg.settings, "web_reach_allowed_domains", "")
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: [(None, None, None, None, ("93.184.216.34", 0))])

    def _boom(*a, **k):
        raise AssertionError("must not attempt network I/O for a refused target")

    monkeypatch.setattr(httpx, "get", _boom)
    reach = WebReach()
    result = reach.fetch_page("https://denied-target.test/page")
    assert result["ok"] is False
    assert "WEB_REACH_BLOCKED_DOMAINS" in result["error"]


def test_fetch_page_refuses_unlisted_when_allowlist_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """fetch_page returns ok=False when the allow list is set and the target is not in it."""
    import packages.config as _cfg
    monkeypatch.setattr(_cfg.settings, "web_reach_allowed_domains", "safe.example.com")
    monkeypatch.setattr(_cfg.settings, "web_reach_blocked_domains", "")

    def _boom(*a, **k):
        raise AssertionError("must not attempt network I/O for a refused target")

    monkeypatch.setattr(httpx, "get", _boom)
    reach = WebReach()
    result = reach.fetch_page("https://other.com/page")
    assert result["ok"] is False
    assert "WEB_REACH_ALLOWED_DOMAINS" in result["error"]


# ---------------------------------------------------------------------------
# search_web fallback — DuckDuckGo hung for 20s on every call from Render
# ---------------------------------------------------------------------------


@pytest.fixture
def _fresh_search_skips(monkeypatch: pytest.MonkeyPatch):
    import agent.web_reach as web_reach_mod

    monkeypatch.setattr(web_reach_mod, "_search_skip_until", {})
    return web_reach_mod


def _hanging_search_engines(calls: list[tuple[str, float]]):
    def fake_get(url, params=None, headers=None, timeout=None, follow_redirects=None):
        calls.append((url, timeout))
        if "duckduckgo" in url or "mojeek" in url:
            raise httpx.ConnectTimeout("timed out")
        body = {"query": {"search": [{"title": "Autonomous agent"}]}}
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))
    return fake_get


def test_search_web_falls_back_when_duckduckgo_hangs(monkeypatch, _fresh_search_skips) -> None:
    calls: list[tuple[str, float]] = []
    monkeypatch.setattr(httpx, "get", _hanging_search_engines(calls))
    result = WebReach().search_web("autonomous agent")
    assert result["ok"] is True
    assert result["backend"] == "wikipedia"
    assert result["results"][0]["url"] == "https://en.wikipedia.org/wiki/Autonomous_agent"
    assert all(timeout <= 6.0 for _, timeout in calls), "each backend is capped well under 20s"


def test_a_hung_backend_is_skipped_on_the_next_search(monkeypatch, _fresh_search_skips) -> None:
    calls: list[tuple[str, float]] = []
    monkeypatch.setattr(httpx, "get", _hanging_search_engines(calls))
    reach = WebReach()
    reach.search_web("first")
    calls.clear()
    reach.search_web("second")
    assert not any("duckduckgo" in url or "mojeek" in url for url, _ in calls)
