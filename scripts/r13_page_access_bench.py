#!/usr/bin/env python3
"""R13 page-access benchmark: Exa, Browserbase, Browser Use, Hoody browser.

Runs the same 20 links (LINKS below) through each backend that has credentials:

  * EXA_API_KEY              -> Exa Contents API
  * BROWSERBASE_API_KEY      -> agent.browser.BrowserSession (Browserbase CDP)
    (optional BROWSERBASE_PROJECT_ID)
  * BROWSER_USE_API_KEY      -> Browser Use Cloud v4 browser + CDP, opened with
                                agent.browser.BrowserSession
  * HOODY_SSH_HOST, HOODY_SSH_KEY, HOODY_SSH_HOST_KEY
                             -> Chromium in the worker image on the Hoody server
                                (docker run --rm -i agency-backend:worker)

Each link passes agent.web_reach.unsafe_target_reason() (rule 14) before any
backend call. A block, login-wall or bot-check page is detected with the repo's
own fetch_url.looks_blocked and never counts as correct. Reddit is only loaded
as a plain page: the runner never clicks a login prompt or solves a CAPTCHA.
Missing credentials skip a backend with a clear status; no paid plan or key is
created. Secrets come from config modules, are never logged, and are scrubbed
from error text.

Usage:
    python3 scripts/r13_page_access_bench.py
    python3 scripts/r13_page_access_bench.py --backend exa --backend hoody_browser
    python3 scripts/r13_page_access_bench.py --out .r13_eval/results.json
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import importlib.util
import json
import logging
import math
import re
import shlex
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.browser import BrowserSession  # noqa: E402
from packages.config import settings  # noqa: E402
from packages.config.page_access_settings import load_page_access_keys  # noqa: E402
from services.hoody_sandbox import parse_target  # noqa: E402

log = logging.getLogger("qwen-proxy")

#: The fixed R13 test set: (URL, expected text marker). Same 20 links for every
#: backend. Link 2 is the blocked Reddit thread from #2375: a browser may get the
#: block page; the runner never clicks a login button or tries to pass a check.
LINKS: tuple[tuple[str, str], ...] = (
    ("https://www.nvidia.com/en-us/glossary/ai-agents/", "OpenShell"),
    (
        "https://www.reddit.com/r/AI_Agents/comments/1x72yi6/"
        "what_are_autonomous_ai_agents_actually_doing_in/",
        "autonomous AI agents",
    ),
    ("https://example.com/", "Example Domain"),
    ("https://en.wikipedia.org/wiki/AI_agent", "autonomous"),
    ("https://arxiv.org/abs/1706.03762", "Attention Is All You Need"),
    ("https://github.com/strikersam/autonomous-ai-agency", "autonomous-ai-agency"),
    ("https://docs.github.com/en/actions", "GitHub Actions"),
    ("https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/403", "403"),
    ("https://www.python.org/", "Python"),
    ("https://fastapi.tiangolo.com/", "FastAPI"),
    ("https://react.dev/learn", "React"),
    ("https://nextjs.org/docs", "Next.js"),
    ("https://x.com/OpenAI", "OpenAI"),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "Rick Astley"),
    ("https://news.ycombinator.com/", "Hacker News"),
    ("https://blog.cloudflare.com/", "Cloudflare"),
    ("https://www.nature.com/", "Nature"),
    ("https://medium.com/", "Medium"),
    ("https://www.wikipedia.org/", "Wikipedia"),
    ("https://www.npmjs.com/package/playwright", "Playwright"),
)

EXA_CONTENTS_URL = "https://api.exa.ai/contents"
BROWSER_USE_BROWSERS_URL = "https://api.browser-use.com/api/v4/browsers"
HOODY_WORKER_IMAGE = "agency-backend:worker"

#: List prices checked 2027-01-01 (free allowances cover a run of this size).
EXA_USD_PER_PAGE = 0.001            # $1 / 1,000 pages, text only
BROWSERBASE_USD_PER_HOUR = 0.12     # Developer overage; free plan has 1 hr/month
BROWSER_USE_USD_PER_MINUTE = 0.001  # $0.06/hr, billed per minute, 1-min minimum

COST_NOTES = {
    "exa": "Exa $1/1k pages (Starter free plan: $10 credits/month)",
    "browserbase": "Browserbase $0.12/browser-hr list; free plan has 1 browser-hr/month",
    "browser_use": "Browser Use $0.06/browser-hr, 1-minute minimum per browser",
    "hoody_browser": "Own Hoody server; no per-page fee ($0)",
}

PAGE_WAIT_S = 1.2
BACKEND_NAMES = ("exa", "browserbase", "browser_use", "hoody_browser")


def _load_fetch_url() -> Any:
    """Load the repo's own block-page detector (.github/scripts/fetch_url.py)."""
    path = ROOT / ".github" / "scripts" / "fetch_url.py"
    spec = importlib.util.spec_from_file_location("_r13_fetch_url", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_FETCH_URL = _load_fetch_url()


def _scrub(text: str) -> str:
    """Remove secret values and Browserbase apiKey values from *text* (rule 6)."""
    keys = load_page_access_keys()
    values = (
        keys.exa_api_key, keys.browser_use_api_key,
        keys.hoody_ssh_key, keys.hoody_ssh_host_key,
        settings.browserbase_api_key,
    )
    out = text
    for value in values:
        if len(value) >= 6:
            out = out.replace(value, "***").replace(value.replace("\n", "\\n"), "***")
    return re.sub(r"(apiKey=)[^&\s'\"]+", r"\1***", out, flags=re.IGNORECASE)


def _base_record(url: str) -> dict[str, Any]:
    return {
        "url": url, "ok": False, "text": "", "title": "",
        "error": "", "time_s": 0.0, "cost_usd": 0.0,
    }


def _finish(rec: dict[str, Any], url: str, marker: str) -> dict[str, Any]:
    """Fill the common fields and decide whether the page was read correctly."""
    text = str(rec.pop("text", "") or "")
    error = str(rec.get("error") or "")
    ok = bool(rec.get("ok")) and bool(text) and not error
    rec.update(
        url=url, ok=ok, chars=len(text),
        blocked=ok and bool(_FETCH_URL.looks_blocked(text)),
        marker_found=ok and marker.lower() in text.lower(),
        title=str(rec.get("title") or "")[:200],
        error=error[:300],
        time_s=round(float(rec.get("time_s") or 0.0), 2),
        cost_usd=round(float(rec.get("cost_usd") or 0.0), 6),
    )
    if not ok and not rec["error"]:
        rec["error"] = "no text returned"
    rec["correct"] = bool(ok and not rec["blocked"] and rec["marker_found"])
    return rec


# ---------------------------------------------------------------------------
# HTTP helper (stdlib only; tests monkeypatch this; called via asyncio.to_thread)
# ---------------------------------------------------------------------------

def _safe_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {"raw": raw[:500]}


def _http_json(
    method: str, url: str, headers: dict[str, str],
    payload: dict[str, Any] | None = None, timeout: float = 90.0,
) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - fixed service URL
            return int(getattr(resp, "status", 200)), _safe_json(
                resp.read().decode("utf-8", errors="replace")
            )
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return int(exc.code), _safe_json(body)


def _http_error_text(status: int, data: Any) -> str:
    detail = ""
    if isinstance(data, dict):
        for key in ("error", "detail", "message", "raw"):
            value = data.get(key)
            if value:
                detail = str(value)[:200]
                break
    return _scrub(f"HTTP {status}: {detail}" if detail else f"HTTP {status}")


# ---------------------------------------------------------------------------
# Exa Contents API
# ---------------------------------------------------------------------------

def _exa_state(data: dict[str, Any], url: str) -> str:
    raw = data.get("statuses")
    statuses = [s for s in raw if isinstance(s, dict)] if isinstance(raw, list) else []
    item = next((s for s in statuses if s.get("id") == url), statuses[0] if statuses else {})
    return str(item.get("status") or "success").lower()


async def _read_exa(url: str, marker: str) -> dict[str, Any]:
    rec = _base_record(url)
    key = load_page_access_keys().exa_api_key
    headers = {"x-api-key": key, "Content-Type": "application/json"}
    t0 = time.monotonic()
    try:
        status, data = await asyncio.to_thread(
            _http_json, "POST", EXA_CONTENTS_URL, headers,
            {"urls": [url], "text": True}, 120,
        )
        if not 200 <= status < 300:
            rec["error"] = _http_error_text(status, data)
            return rec
        data = data if isinstance(data, dict) else {}
        raw_results = data.get("results")
        results = [r for r in raw_results if isinstance(r, dict)] if isinstance(raw_results, list) else []
        result = next((r for r in results if r.get("url") == url), results[0] if results else {})
        text = str(result.get("text") or "")
        state = _exa_state(data, url)
        rec.update(text=text, title=str(result.get("title") or ""),
                   ok=bool(text) and state == "success")
        if not rec["ok"]:
            rec["error"] = f"Exa status {state}" if state != "success" else "Exa returned no text"
        cost = data.get("costDollars")
        cost = cost.get("total") if isinstance(cost, dict) else None
        if isinstance(cost, (int, float)):
            rec["cost_usd"] = float(cost)
        elif rec["ok"]:
            rec["cost_usd"] = EXA_USD_PER_PAGE
    except Exception as exc:  # noqa: BLE001 - one page failure must not stop the run
        rec["error"] = _scrub(str(exc))[:300]
    finally:
        rec["time_s"] = time.monotonic() - t0
    return rec


# ---------------------------------------------------------------------------
# Browser readers (agent.browser.BrowserSession)
# ---------------------------------------------------------------------------

async def _browser_read(cdp_url: str | None, url: str) -> tuple[str, str]:
    """Open *url* through agent.browser.BrowserSession; return (title, text)."""
    session = BrowserSession(cdp_url=cdp_url, enabled=True)
    if not session.available:
        raise RuntimeError("Playwright is missing; install requirements.txt")
    await session.start()
    try:
        nav = await session.navigate(url)
        if not nav.success:
            raise RuntimeError(nav.result)
        await asyncio.sleep(PAGE_WAIT_S)
        state = await session.get_state()
        text = await session.evaluate("document.body ? document.body.innerText : ''")
        if not text.success:
            raise RuntimeError(text.result)
        return (state.title if state else ""), text.result
    finally:
        await session.stop()


async def _read_browserbase(url: str, marker: str) -> dict[str, Any]:
    rec = _base_record(url)
    t0 = time.monotonic()
    try:
        title, text = await _browser_read(None, url)
        rec.update(title=title, text=text, ok=bool(text))
        if not text:
            rec["error"] = "Browserbase returned no text"
    except Exception as exc:  # noqa: BLE001
        rec["error"] = _scrub(str(exc))[:300]
    elapsed = time.monotonic() - t0
    rec["time_s"] = elapsed
    rec["cost_usd"] = elapsed / 3600.0 * BROWSERBASE_USD_PER_HOUR
    return rec


async def _stop_browser_use(
    browser_id: str, headers: dict[str, str], rec: dict[str, Any],
) -> None:
    try:
        status, _ = await asyncio.to_thread(
            _http_json, "PATCH", f"{BROWSER_USE_BROWSERS_URL}/{browser_id}",
            headers, {"action": "stop"}, 30,
        )
        if not 200 <= status < 300:
            rec["cleanup_error"] = f"stop returned HTTP {status}"
    except Exception as exc:  # noqa: BLE001 - still report the page result
        rec["cleanup_error"] = _scrub(str(exc))[:200]


async def _read_browser_use(url: str, marker: str) -> dict[str, Any]:
    rec = _base_record(url)
    key = load_page_access_keys().browser_use_api_key
    headers = {"X-Browser-Use-API-Key": key, "Content-Type": "application/json"}
    t0 = time.monotonic()
    browser_id = ""
    try:
        status, data = await asyncio.to_thread(
            _http_json, "POST", BROWSER_USE_BROWSERS_URL, headers, {}, 90,
        )
        if not 200 <= status < 300:
            rec["error"] = _http_error_text(status, data)
            return rec
        data = data if isinstance(data, dict) else {}
        browser_id = str(data.get("id") or "")
        cdp_url = str(data.get("cdpUrl") or "")
        if not browser_id or not cdp_url:
            rec["error"] = "Browser Use create returned no id or cdpUrl (restricted key?)"
            return rec
        title, text = await _browser_read(cdp_url, url)
        rec.update(title=title, text=text, ok=bool(text))
        if not text:
            rec["error"] = "Browser Use returned no text"
    except Exception as exc:  # noqa: BLE001
        rec["error"] = _scrub(str(exc))[:300]
    finally:
        elapsed = time.monotonic() - t0
        rec["time_s"] = elapsed
        if browser_id:
            await _stop_browser_use(browser_id, headers, rec)
            minutes = max(1, math.ceil(elapsed / 60.0))
            rec["cost_usd"] = minutes * BROWSER_USE_USD_PER_MINUTE
    return rec


# ---------------------------------------------------------------------------
# Hoody browser (SSH -> Chromium in a worker-image container)
# ---------------------------------------------------------------------------

_HOODY_SCRIPT = r'''
import base64, json, sys, time
items = json.loads(base64.b64decode(sys.argv[1]).decode())

def emit(rec):
    sys.stdout.write("R13_JSON " + json.dumps(rec) + "\n")
    sys.stdout.flush()

try:
    from playwright.sync_api import sync_playwright
except Exception as exc:
    for it in items:
        emit({"url": it["url"], "ok": False, "error": "playwright import failed: %s" % str(exc)[:200]})
    sys.exit(0)

with sync_playwright() as p:
    try:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
    except Exception as exc:
        for it in items:
            emit({"url": it["url"], "ok": False, "error": "browser launch failed: %s" % str(exc)[:200]})
        sys.exit(0)
    for it in items:
        rec = {"url": it["url"], "ok": False, "title": "", "text": "", "error": "", "time_s": 0.0}
        t0 = time.monotonic()
        ctx = None
        try:
            ctx = browser.new_context(user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"))
            page = ctx.new_page()
            page.goto(it["url"], wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1200)
            rec["title"] = (page.title() or "")[:200]
            text = page.evaluate("document.body ? document.body.innerText : ''") or ""
            rec["text"] = str(text)
            rec["ok"] = bool(text)
        except Exception as exc:
            rec["error"] = str(exc)[:200]
        finally:
            rec["time_s"] = time.monotonic() - t0
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:
                    pass
        emit(rec)
    try:
        browser.close()
    except Exception:
        pass
'''


async def _ssh_cmd(
    conn: Any, argv: list[str], *, timeout: float = 60, stdin: bytes | None = None,
) -> tuple[int, str, str]:
    proc = await conn.create_process(shlex.join(argv), encoding=None)
    if stdin:
        proc.stdin.write(stdin)
    proc.stdin.write_eof()
    try:
        res = await proc.wait(check=False, timeout=timeout)
    except Exception:  # noqa: BLE001 - timeout or lost channel
        try:
            proc.close()
        except Exception:  # noqa: BLE001
            pass
        return 124, "", "ssh command timed out"
    out = res.stdout.decode("utf-8", errors="replace") if isinstance(res.stdout, bytes) else str(res.stdout or "")
    err = res.stderr.decode("utf-8", errors="replace") if isinstance(res.stderr, bytes) else str(res.stderr or "")
    code = res.exit_status if res.exit_status is not None else -1
    return int(code), out, err


def _parse_remote_output(stdout: str) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    for line in stdout.splitlines():
        if not line.startswith("R13_JSON "):
            continue
        try:
            rec = json.loads(line[len("R13_JSON "):])
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and rec.get("url"):
            records[str(rec["url"])] = rec
    return records


async def _run_hoody_async(
    guarded: list[tuple[str, str, str | None]],
) -> dict[str, dict[str, Any]]:
    allowed = [(url, marker) for url, marker, reason in guarded if not reason]
    if not allowed:
        return {}
    keys = load_page_access_keys()
    target = parse_target(keys.hoody_ssh_host)
    pattern = target.host if target.port == 22 else f"[{target.host}]:{target.port}"
    import asyncssh

    conn = await asyncssh.connect(
        target.host, port=target.port, username=target.user,
        client_keys=[asyncssh.import_private_key(keys.hoody_ssh_key)],
        known_hosts=asyncssh.import_known_hosts(f"{pattern} {keys.hoody_ssh_host_key}\n"),
        connect_timeout=20,
    )
    try:
        payload = base64.b64encode(
            json.dumps([{"url": u, "marker": m} for u, m in allowed]).encode("utf-8")
        ).decode("ascii")
        argv = ["docker", "run", "--rm", "-i", "--shm-size=1g",
                HOODY_WORKER_IMAGE, "python", "-", payload]
        code, stdout, stderr = await _ssh_cmd(
            conn, argv, timeout=900, stdin=_HOODY_SCRIPT.encode("utf-8"),
        )
        records = _parse_remote_output(stdout)
        tail = _scrub(stderr.strip()[:200]) if stderr else ""
        out: dict[str, dict[str, Any]] = {}
        for url, marker in allowed:
            rec = records.get(url) or _base_record(url)
            if not rec.get("ok") and not rec.get("error") and (code != 0 or tail):
                rec["error"] = (
                    f"hoody script exit {code}: {tail}" if tail else f"hoody script exit {code}"
                )
            out[url] = rec
        return out
    finally:
        conn.close()


def _hoody_pages(
    guarded: list[tuple[str, str, str | None]], remote: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    for url, marker, reason in guarded:
        if reason:
            rec = _base_record(url)
            rec["error"] = f"refused by SSRF guard: {reason}"
        else:
            rec = remote.get(url) or _base_record(url)
        rec.setdefault("cost_usd", 0.0)
        pages.append(_finish(rec, url, marker))
    return pages


# ---------------------------------------------------------------------------
# Shared helpers and backends
# ---------------------------------------------------------------------------

def _ssrf_reason(url: str) -> str | None:
    """Rule 14: every address must pass the agent's own SSRF guard."""
    try:
        from agent.web_reach import unsafe_target_reason
    except Exception as exc:  # noqa: BLE001 - fail closed
        return f"URL safety check unavailable ({exc})"
    return unsafe_target_reason(url)


def _guarded_links(links: list[tuple[str, str]]) -> list[tuple[str, str, str | None]]:
    return [(url, marker, _ssrf_reason(url)) for url, marker in links]


def _load_links(path: Path) -> list[tuple[str, str]]:
    links: list[tuple[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 2 or not parts[0].strip():
            raise ValueError(f"bad link line in {path}: {line!r}")
        links.append((parts[0].strip(), parts[1].strip()))
    return links


def _summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    timed = [float(r.get("time_s") or 0.0) for r in records if float(r.get("time_s") or 0.0) > 0]
    return {
        "links": len(records),
        "pages_attempted": len(timed),
        "pages_read": sum(1 for r in records if r.get("ok") and not r.get("blocked")),
        "pages_correct": sum(1 for r in records if r.get("correct")),
        "total_time_s": round(sum(float(r.get("time_s") or 0.0) for r in records), 2),
        "avg_time_s": round(sum(timed) / len(timed), 2) if timed else 0.0,
        "total_cost_usd": round(sum(float(r.get("cost_usd") or 0.0) for r in records), 6),
    }


def _skipped_block(
    name: str, missing: list[str], guarded: list[tuple[str, str, str | None]],
) -> dict[str, Any]:
    pages: list[dict[str, Any]] = []
    for url, marker, _reason in guarded:
        rec = _base_record(url)
        rec["error"] = f"missing credentials: {', '.join(missing)}"
        pages.append(_finish(rec, url, marker))
    return {
        "status": "missing_credentials", "missing": missing,
        "cost_note": COST_NOTES[name], "summary": _summarize(pages), "pages": pages,
    }


async def _run_single(
    name: str, guarded: list[tuple[str, str, str | None]],
    adapter: Any, missing: list[str],
) -> dict[str, Any]:
    if missing:
        return _skipped_block(name, missing, guarded)
    pages: list[dict[str, Any]] = []
    for url, marker, reason in guarded:
        if reason:
            rec = _base_record(url)
            rec["error"] = f"refused by SSRF guard: {reason}"
        else:
            try:
                rec = await adapter(url, marker)
            except Exception as exc:  # noqa: BLE001
                rec = _base_record(url)
                rec["error"] = _scrub(str(exc))[:300]
        pages.append(_finish(rec, url, marker))
    return {
        "status": "ran", "missing": [],
        "cost_note": COST_NOTES[name], "summary": _summarize(pages), "pages": pages,
    }


async def _run_hoody_backend(
    guarded: list[tuple[str, str, str | None]],
) -> dict[str, Any]:
    keys = load_page_access_keys()
    missing = [
        name for name, value in (
            ("HOODY_SSH_HOST", keys.hoody_ssh_host),
            ("HOODY_SSH_KEY", keys.hoody_ssh_key),
            ("HOODY_SSH_HOST_KEY", keys.hoody_ssh_host_key),
        ) if not value
    ]
    if missing:
        return _skipped_block("hoody_browser", missing, guarded)
    error = ""
    try:
        remote = await _run_hoody_async(guarded)
    except Exception as exc:  # noqa: BLE001 - report the backend failure per link
        error = _scrub(str(exc))[:300]
        message = f"hoody browser unavailable: {error}"
        remote = {}
        for url, _marker, reason in guarded:
            if not reason:
                rec = _base_record(url)
                rec["error"] = message
                remote[url] = rec
    pages = _hoody_pages(guarded, remote)
    block = {
        "status": "error" if error else "ran", "missing": [],
        "cost_note": COST_NOTES["hoody_browser"],
        "summary": _summarize(pages), "pages": pages,
    }
    if error:
        block["error"] = error
    return block


async def run_backend_async(
    name: str, guarded: list[tuple[str, str, str | None]],
) -> dict[str, Any]:
    """Run one backend over the guarded links and return its result block."""
    keys = load_page_access_keys()
    if name == "exa":
        missing = [] if keys.exa_api_key else ["EXA_API_KEY"]
        return await _run_single(name, guarded, _read_exa, missing)
    if name == "browserbase":
        missing = [] if settings.browserbase_api_key else ["BROWSERBASE_API_KEY"]
        return await _run_single(name, guarded, _read_browserbase, missing)
    if name == "browser_use":
        missing = [] if keys.browser_use_api_key else ["BROWSER_USE_API_KEY"]
        return await _run_single(name, guarded, _read_browser_use, missing)
    if name == "hoody_browser":
        return await _run_hoody_backend(guarded)
    raise ValueError(f"unknown backend: {name}")


def run_backend(name: str, guarded: list[tuple[str, str, str | None]]) -> dict[str, Any]:
    """Run one backend from synchronous code."""
    return asyncio.run(run_backend_async(name, guarded))


def _log_summary(selected: list[str], results: dict[str, Any]) -> None:
    log.info("%-16s %5s %7s %7s %9s  %s",
             "backend", "read", "correct", "avg_s", "cost_usd", "note")
    for name in selected:
        block = results["backends"][name]
        if block.get("status") == "missing_credentials":
            log.info("%-16s missing credentials: %s", name, ", ".join(block.get("missing", [])))
            continue
        summary = block["summary"]
        log.info(
            "%-16s %5d %7d %7.2f %9.4f  %s", name,
            summary["pages_read"], summary["pages_correct"],
            summary["avg_time_s"], summary["total_cost_usd"], block["cost_note"],
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="R13 page-access benchmark")
    parser.add_argument(
        "--backend", action="append", choices=BACKEND_NAMES,
        help="backend to run (repeatable; default: all four)",
    )
    parser.add_argument(
        "--out", default=str(ROOT / ".r13_eval" / "r13_results.json"),
        help="path for the JSON results file",
    )
    parser.add_argument(
        "--links", help="optional TSV file: URL<TAB>expected marker (default: built-in 20)",
    )
    args = parser.parse_args(argv)

    links = _load_links(Path(args.links)) if args.links else list(LINKS)
    guarded = _guarded_links(links)
    selected = [b for b in BACKEND_NAMES if b in (args.backend or list(BACKEND_NAMES))]

    results: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "links": [{"url": u, "marker": m} for u, m in links],
        "backends": {},
    }
    for name in selected:
        results["backends"][name] = run_backend(name, guarded)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    _log_summary(selected, results)
    log.info("Results written to %s", out_path)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    raise SystemExit(main())
