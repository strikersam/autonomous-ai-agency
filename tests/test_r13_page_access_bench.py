"""Tests for scripts/r13_page_access_bench.py (no network or real keys)."""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "r13_page_access_bench.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("r13_page_access_bench", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def bench():
    return _load_module()


def _clear_env(monkeypatch, bench):
    for name in (
        "EXA_API_KEY", "BROWSER_USE_API_KEY", "HOODY_SSH_HOST",
        "HOODY_SSH_KEY", "HOODY_SSH_HOST_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(bench.settings, "browserbase_api_key", "", raising=False)
    monkeypatch.setattr(bench.settings, "browserbase_project_id", "", raising=False)


def test_links_are_twenty_unique_https_urls(bench):
    assert len(bench.LINKS) == 20
    urls = [url for url, _ in bench.LINKS]
    assert len(set(urls)) == 20
    assert all(url.startswith("https://") for url in urls)
    assert all(marker.strip() for _, marker in bench.LINKS)


def test_exa_success_reports_text_marker_time_and_cost(bench, monkeypatch):
    _clear_env(monkeypatch, bench)
    monkeypatch.setenv("EXA_API_KEY", "test-exa-key")
    monkeypatch.setattr(
        bench, "_http_json",
        lambda *a, **k: (200, {
            "results": [{"url": "https://example.com/", "title": "Example Domain",
                         "text": "Example Domain This domain is for use in examples."}],
            "statuses": [{"id": "https://example.com/", "status": "success"}],
            "costDollars": {"total": 0.001},
        }),
    )
    rec = asyncio.run(bench._read_exa("https://example.com/", "Example Domain"))
    rec = bench._finish(rec, "https://example.com/", "Example Domain")
    assert rec["ok"] is True
    assert rec["blocked"] is False
    assert rec["marker_found"] is True
    assert rec["correct"] is True
    assert rec["chars"] > 0
    assert rec["cost_usd"] == pytest.approx(0.001)
    assert rec["time_s"] >= 0


def test_exa_blocked_page_with_marker_is_not_correct(bench, monkeypatch):
    _clear_env(monkeypatch, bench)
    monkeypatch.setenv("EXA_API_KEY", "test-exa-key")
    blocked_text = (
        "autonomous AI agents discussion. Whoa there, pardner! Your request "
        "has been blocked due to a network policy. " + ("x" * 600)
    )
    monkeypatch.setattr(
        bench, "_http_json",
        lambda *a, **k: (200, {
            "results": [{"url": "https://www.reddit.com/x", "text": blocked_text}],
            "statuses": [{"id": "https://www.reddit.com/x", "status": "success"}],
        }),
    )
    rec = asyncio.run(bench._read_exa("https://www.reddit.com/x", "autonomous AI agents"))
    rec = bench._finish(rec, "https://www.reddit.com/x", "autonomous AI agents")
    assert rec["marker_found"] is True
    assert rec["blocked"] is True
    assert rec["correct"] is False


def test_exa_http_error_is_recorded(bench, monkeypatch):
    _clear_env(monkeypatch, bench)
    monkeypatch.setenv("EXA_API_KEY", "test-exa-key")
    monkeypatch.setattr(bench, "_http_json", lambda *a, **k: (402, {"error": "no credits"}))
    rec = asyncio.run(bench._read_exa("https://example.com/", "Example Domain"))
    rec = bench._finish(rec, "https://example.com/", "Example Domain")
    assert rec["ok"] is False
    assert rec["correct"] is False
    assert "402" in rec["error"]
    assert rec["cost_usd"] == 0.0


def test_missing_credentials_skips_backend_without_network(bench, monkeypatch):
    _clear_env(monkeypatch, bench)
    guarded = [("https://example.com/", "Example Domain", None)]
    monkeypatch.setattr(
        bench, "_http_json",
        lambda *a, **k: pytest.fail("network must not be called without a key"),
    )
    block = bench.run_backend("exa", guarded)
    assert block["status"] == "missing_credentials"
    assert block["missing"] == ["EXA_API_KEY"]
    assert block["summary"]["pages_correct"] == 0
    assert "missing credentials" in block["pages"][0]["error"]


def test_browser_use_creates_reads_stops_and_counts_one_minute(bench, monkeypatch):
    _clear_env(monkeypatch, bench)
    monkeypatch.setenv("BROWSER_USE_API_KEY", "bu-test-key")
    calls = []

    def fake_http(method, url, headers, payload=None, timeout=90.0):
        calls.append((method, url, headers, payload))
        if method == "POST":
            return 201, {"id": "browser-1", "cdpUrl": "wss://cdp.example/1"}
        if method == "PATCH":
            return 200, {"stopped": True}
        raise AssertionError(f"unexpected {method} {url}")

    async def fake_read(cdp_url, url):
        assert cdp_url == "wss://cdp.example/1"
        return "Attention Is All You Need", "Attention Is All You Need"

    monkeypatch.setattr(bench, "_http_json", fake_http)
    monkeypatch.setattr(bench, "_browser_read", fake_read)
    url = "https://arxiv.org/abs/1706.03762"
    rec = asyncio.run(bench._read_browser_use(url, "Attention Is All You Need"))
    rec = bench._finish(rec, url, "Attention Is All You Need")
    assert rec["ok"] is True
    assert rec["correct"] is True
    assert rec["cost_usd"] == pytest.approx(0.001)
    methods = [(m, u) for m, u, _, _ in calls]
    assert ("POST", "https://api.browser-use.com/api/v4/browsers") in methods
    assert ("PATCH", "https://api.browser-use.com/api/v4/browsers/browser-1") in methods
    assert calls[-1][3] == {"action": "stop"}


def test_browserbase_uses_browser_session_and_scrubs_api_key(bench, monkeypatch):
    _clear_env(monkeypatch, bench)
    monkeypatch.setattr(bench.settings, "browserbase_api_key", "bb-secret-123", raising=False)
    monkeypatch.setattr(bench.settings, "browserbase_project_id", "proj-9", raising=False)
    seen = {}

    async def fake_read(cdp_url, url):
        seen["cdp_url"] = cdp_url or bench.settings.browserbase_connect_url
        raise RuntimeError(f"connect failed for {seen['cdp_url']}")

    monkeypatch.setattr(bench, "_browser_read", fake_read)
    rec = asyncio.run(bench._read_browserbase("https://example.com/", "Example Domain"))
    rec = bench._finish(rec, "https://example.com/", "Example Domain")
    assert "bb-secret-123" not in rec["error"]
    assert "proj-9" in seen["cdp_url"]
    assert rec["ok"] is False
    assert rec["correct"] is False
    assert rec["cost_usd"] >= 0


def test_hoody_output_parsing_and_finish_marks_blocked(bench):
    lines = [
        "noise",
        "R13_JSON " + json.dumps({
            "url": "https://example.com/", "ok": True, "time_s": 0.5,
            "title": "Example", "error": "", "text": "Example Domain",
        }),
        "R13_JSON " + json.dumps({
            "url": "https://www.reddit.com/x", "ok": True, "time_s": 0.7,
            "title": "Blocked", "error": "",
            "text": "autonomous AI agents. Whoa there, pardner! Your request has been "
                    "blocked due to a network policy.",
        }),
    ]
    parsed = bench._parse_remote_output("\n".join(lines))
    assert set(parsed) == {"https://example.com/", "https://www.reddit.com/x"}

    rec = bench._finish(
        dict(parsed["https://www.reddit.com/x"]), "https://www.reddit.com/x",
        "autonomous AI agents",
    )
    assert rec["blocked"] is True
    assert rec["correct"] is False
    assert "text" not in rec


def test_hoody_missing_credentials_lists_names(bench, monkeypatch):
    _clear_env(monkeypatch, bench)
    block = bench.run_backend(
        "hoody_browser", [("https://example.com/", "Example Domain", None)],
    )
    assert block["status"] == "missing_credentials"
    assert block["missing"] == ["HOODY_SSH_HOST", "HOODY_SSH_KEY", "HOODY_SSH_HOST_KEY"]


def test_summary_counts_blocks_and_failures(bench):
    pages = [
        bench._finish({"url": "u1", "ok": True, "text": "m", "time_s": 1.0,
                       "cost_usd": 0.001}, "u1", "m"),
        bench._finish({"url": "u2", "ok": True, "time_s": 2.0, "cost_usd": 0.0,
                       "text": "m Whoa there, pardner! Your request has been "
                               "blocked due to a network policy."}, "u2", "m"),
        bench._finish({"url": "u3", "ok": False, "error": "boom", "time_s": 3.0,
                       "cost_usd": 0.0}, "u3", "m"),
    ]
    summary = bench._summarize(pages)
    assert summary["pages_attempted"] == 3
    assert summary["pages_read"] == 1
    assert summary["pages_correct"] == 1
    assert summary["total_time_s"] == 6.0
    assert summary["avg_time_s"] == 2.0
    assert summary["total_cost_usd"] == pytest.approx(0.001)


def test_cli_without_keys_writes_missing_status_and_exits_zero(bench, monkeypatch, tmp_path):
    _clear_env(monkeypatch, bench)
    monkeypatch.setattr(bench, "_ssrf_reason", lambda url: None)
    out = tmp_path / "results.json"
    code = bench.main(["--out", str(out)])
    assert code == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert len(data["links"]) == 20
    assert set(data["backends"]) == {
        "exa", "browserbase", "browser_use", "hoody_browser"
    }
    for block in data["backends"].values():
        assert block["status"] == "missing_credentials"
        assert block["summary"]["pages_correct"] == 0
