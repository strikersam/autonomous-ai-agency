#!/usr/bin/env python3
"""R13 page-access benchmark: Exa, Browserbase, Browser Use, Hoody browser.

Runs the same 20 links through each backend that has credentials:

  * ``EXA_API_KEY``                    -> POST https://api.exa.ai/contents
  * ``BROWSERBASE_API_KEY`` (optional
    ``BROWSERBASE_PROJECT_ID``)       -> Browserbase CDP session via Playwright
  * ``BROWSER_USE_API_KEY``           -> Browser Use Cloud v4 browser + CDP
  * ``HOODY_SSH_HOST``, ``HOODY_SSH_KEY``, ``HOODY_SSH_HOST_KEY``
                                       -> Chromium on the Hoody server over SSH
                                          (inside a running container that has
                                          Playwright, e.g. agency-worker; or on
                                          the host; or one run of the worker
                                          image; overrides: HOODY_BROWSER_CONTAINER,
                                          HOODY_BROWSER_IMAGE)

For every link each backend records: text returned (ok), block/login page
detected (blocked, using fetch_url.looks_blocked), expected marker found,
pages read correctly (ok and not blocked and marker found), time in seconds,
and estimated metered cost in USD. Missing credentials skip a backend with a
clear status; no paid plan or key is created by this script.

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
import math
import os
import re
import shlex
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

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

PAGE_WAIT_MS = 1200
NAV_TIMEOUT_MS = 30000


def _load_block_detector() -> Callable[[str], bool]:
    """Use the repo's own block/login-page detector (fetch_url.looks_blocked)."""
    path = ROOT / ".github" / "scripts" / "fetch_url.py"
    try:
        spec = importlib.util.spec_from_file_location("_r13_fetch_url", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)  # type: ignore[union-attr]
        detector = getattr(module, "looks_blocked", None)
        if callable(detector):
            return detector
    except Exception:  # noqa: BLE001 - fall back to no-block detection below
        pass
    return lambda _text: False


_BLOCK_DETECTOR = _load_block_detector()


def _scrub(text: str) -> str:
    """Remove secret values and Browserbase apiKey query values from an error."""
    out = text
    for name in (
        "EXA_API_KEY", "BROWSERBASE_API_KEY", "BROWSER_USE_API_KEY",
        "HOODY_SSH_KEY", "HOODY_SSH_HOST_KEY", "REDDIT_CLIENT_SECRET",
    ):
        value = (os.environ.get(name) or "").strip()
        if len(value) >= 6:
            for variant in (value, value.replace("\n", "\\n")):
                out = out.replace(variant, "***")
    out = re.sub(r"(apiKey=)[^&\s'\"]+", r"\1***", out, flags=re.IGNORECASE)
    return out


def _base_record(url: str) -> dict[str, Any]:
    return {
        "url": url, "ok": False, "time_s": 0.0, "chars": 0,
        "marker_found": False, "blocked": False, "correct": False,
        "title": "", "error": "", "cost_usd": 0.0,
    }


def _judge_text(text: str, marker: str) -> dict[str, Any]:
    text = text or ""
    return {
        "chars": len(text),
        "marker_found": bool(text) and marker.lower() in text.lower(),
        "blocked": bool(text) and bool(_BLOCK_DETECTOR(text)),
    }


def _finish(
    rec: dict[str, Any], url: str, marker: str, *, head: str | None = None
) -> dict[str, Any]:
    """Fill the common fields and decide whether the page was read correctly."""
    rec.setdefault("url", url)
    if head is not None:
        rec["blocked"] = bool(head) and bool(_BLOCK_DETECTOR(head))
        rec.pop("head", None)
    rec.setdefault("blocked", False)
    rec.setdefault("ok", False)
    rec.setdefault("marker_found", False)
    rec.setdefault("time_s", 0.0)
    rec.setdefault("chars", 0)
    rec.setdefault("title", "")
    rec.setdefault("error", "")
    rec.setdefault("cost_usd", 0.0)
    rec["correct"] = bool(rec["ok"] and not rec["blocked"] and rec["marker_found"])
    return rec


# ---------------------------------------------------------------------------
# HTTP helper (stdlib only; tests monkeypatch this)
# ---------------------------------------------------------------------------

def _safe_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {"raw": raw[:500]}


def _http_json(
    method: str, url: str, headers: dict[str, str],
    payload: dict[str, Any] | None = None, timeout: float = 90,
) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec: B310 - fixed service URLs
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

def _read_exa(url: str, marker: str) -> dict[str, Any]:
    rec = _base_record(url)
    key = os.environ.get("EXA_API_KEY", "").strip()
    headers = {"x-api-key": key, "Content-Type": "application/json"}
    t0 = time.monotonic()
    try:
        status, data = _http_json(
            "POST", EXA_CONTENTS_URL, headers,
            {"urls": [url], "text": True}, timeout=120,
        )
        if not 200 <= status < 300:
            rec["error"] = _http_error_text(status, data)
            return rec
        results = data.get("results") if isinstance(data, dict) else None
        results = results if isinstance(results, list) else []
        result = next(
            (r for r in results if isinstance(r, dict) and r.get("url") == url),
            results[0] if results and isinstance(results[0], dict) else {},
        )
        text = str(result.get("text") or "")
        statuses = data.get("statuses") if isinstance(data, dict) else None
        statuses = statuses if isinstance(statuses, list) else []
        url_status = next(
            (s for s in statuses if isinstance(s, dict) and s.get("id") == url),
            statuses[0] if statuses and isinstance(statuses[0], dict) else {},
        )
        text_state = str(url_status.get("status") or "success").lower()
        rec.update(_judge_text(text, marker))
        rec["ok"] = bool(text)
        rec["title"] = str(result.get("title") or "")[:200]
        if not text:
            rec["error"] = f"Exa status {text_state}" if text_state != "success" else "Exa returned no text"
        cost = None
        if isinstance(data, dict) and isinstance(data.get("costDollars"), dict):
            cost = data["costDollars"].get("total")
        if isinstance(cost, (int, float)):
            rec["cost_usd"] = round(float(cost), 6)
        elif rec["ok"]:
            rec["cost_usd"] = EXA_USD_PER_PAGE
    except Exception as exc:  # noqa: BLE001 - one page failure must not stop the run
        rec["error"] = _scrub(str(exc))[:300]
    finally:
        rec["time_s"] = round(time.monotonic() - t0, 2)
    return rec


# ---------------------------------------------------------------------------
# Playwright CDP reader (Browserbase and Browser Use)
# ---------------------------------------------------------------------------

def _cdp_read(cdp_url: str, url: str) -> dict[str, Any]:
    """Connect over CDP, open *url*, wait for render, return title and text."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(cdp_url, timeout=45000)
        try:
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            page = ctx.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                page.wait_for_timeout(PAGE_WAIT_MS)
                title = page.title() or ""
                text = page.evaluate("document.body ? document.body.innerText : ''") or ""
            finally:
                try:
                    page.close()
                except Exception:  # noqa: BLE001 - page may already be closed
                    pass
        finally:
            try:
                browser.close()
            except Exception:  # noqa: BLE001 - connection may already be closed
                pass
    return {"title": str(title)[:200], "text": str(text)}


def _read_browserbase(url: str, marker: str) -> dict[str, Any]:
    rec = _base_record(url)
    key = os.environ.get("BROWSERBASE_API_KEY", "").strip()
    project = os.environ.get("BROWSERBASE_PROJECT_ID", "").strip()
    params = {"apiKey": key}
    if project:
        params["projectId"] = project
    cdp_url = "wss://connect.browserbase.com?" + urllib.parse.urlencode(params)
    t0 = time.monotonic()
    try:
        got = _cdp_read(cdp_url, url)
        text = got["text"]
        rec.update(_judge_text(text, marker))
        rec["ok"] = bool(text)
        rec["title"] = got["title"]
        if not rec["ok"]:
            rec["error"] = "Browserbase returned no text"
    except Exception as exc:  # noqa: BLE001
        rec["error"] = _scrub(str(exc))[:300]
    finally:
        rec["time_s"] = round(time.monotonic() - t0, 2)
        rec["cost_usd"] = round(rec["time_s"] / 3600.0 * BROWSERBASE_USD_PER_HOUR, 6)
    return rec


def _read_browser_use(url: str, marker: str) -> dict[str, Any]:
    rec = _base_record(url)
    key = os.environ.get("BROWSER_USE_API_KEY", "").strip()
    headers = {"X-Browser-Use-API-Key": key, "Content-Type": "application/json"}
    t0 = time.monotonic()
    t_end: float | None = None
    browser_id = ""
    lifetime = 0.0
    try:
        status, data = _http_json(
            "POST", BROWSER_USE_BROWSERS_URL, headers, {"timeout": 5}, timeout=90,
        )
        if status in (400, 422):
            # Some API revisions reject optional fields; retry with an empty body.
            status, data = _http_json("POST", BROWSER_USE_BROWSERS_URL, headers, {}, timeout=90)
        if not 200 <= status < 300:
            rec["error"] = _http_error_text(status, data)
        else:
            data = data if isinstance(data, dict) else {}
            browser_id = str(data.get("id") or "")
            cdp_url = str(data.get("cdpUrl") or "")
            if not browser_id or not cdp_url:
                rec["error"] = "Browser Use create returned no id or cdpUrl (restricted key?)"
            else:
                got = _cdp_read(cdp_url, url)
                text = got["text"]
                rec.update(_judge_text(text, marker))
                rec["ok"] = bool(text)
                rec["title"] = got["title"]
                if not rec["ok"]:
                    rec["error"] = "Browser Use returned no text"
    except Exception as exc:  # noqa: BLE001
        rec["error"] = _scrub(str(exc))[:300]
    finally:
        t_end = time.monotonic()
        if browser_id:
            try:
                stop_status, _ = _http_json(
                    "PATCH", f"{BROWSER_USE_BROWSERS_URL}/{browser_id}",
                    headers, {"action": "stop"}, timeout=30,
                )
                if not 200 <= stop_status < 300:
                    rec["cleanup_error"] = f"stop returned HTTP {stop_status}"
            except Exception as exc:  # noqa: BLE001 - still report the page result
                rec["cleanup_error"] = _scrub(str(exc))[:200]
        lifetime = time.monotonic() - t0
        rec["time_s"] = round(t_end - t0, 2)
        if browser_id:
            minutes = max(1, math.ceil(lifetime / 60.0))
            rec["cost_usd"] = round(minutes * BROWSER_USE_USD_PER_MINUTE, 6)
    return rec


# ---------------------------------------------------------------------------
# Hoody browser (SSH -> Playwright inside a container or on the host)
# ---------------------------------------------------------------------------

_HOODY_SCRIPT = r'''
import base64, json, sys, time
items = json.loads(base64.b64decode(sys.argv[1]).decode())

def emit(rec):
    print("R13_JSON " + json.dumps(rec), flush=True)

try:
    from playwright.sync_api import sync_playwright
except Exception as exc:
    for it in items:
        emit({"url": it["url"], "ok": False, "time_s": 0.0, "chars": 0,
              "marker_found": False, "title": "", "head": "",
              "error": "playwright import failed: %s" % str(exc)[:200]})
    sys.exit(0)

with sync_playwright() as p:
    try:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
    except Exception as exc:
        for it in items:
            emit({"url": it["url"], "ok": False, "time_s": 0.0, "chars": 0,
                  "marker_found": False, "title": "", "head": "",
                  "error": "browser launch failed: %s" % str(exc)[:200]})
        sys.exit(0)
    for it in items:
        url = it["url"]; marker = it["marker"]
        rec = {"url": url, "ok": False, "time_s": 0.0, "chars": 0,
               "marker_found": False, "title": "", "head": "", "error": ""}
        t0 = time.monotonic()
        ctx = None
        try:
            ctx = browser.new_context(user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"))
            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1200)
            rec["title"] = (page.title() or "")[:200]
            text = page.evaluate("document.body ? document.body.innerText : ''") or ""
            text = str(text)
            rec["ok"] = bool(text)
            rec["chars"] = len(text)
            rec["marker_found"] = marker.lower() in text.lower()
            rec["head"] = text[:1600]
        except Exception as exc:
            rec["error"] = str(exc)[:200]
        finally:
            rec["time_s"] = round(time.monotonic() - t0, 2)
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


def _parse_ssh_target(raw: str) -> tuple[str, str, int]:
    user, text = "agency", (raw or "").strip()
    if "@" in text:
        user, text = text.rsplit("@", 1)
    port = 22
    if text.count(":") == 1:
        text, port_raw = text.split(":")
        port = int(port_raw)
    if not text or not user or not 0 < port < 65536:
        raise ValueError("HOODY_SSH_HOST must be [user@]host[:port]")
    return user, text, port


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


async def _pick_hoody_exec(conn: Any) -> tuple[str, str | None, str]:
    """Find a Python with Playwright: running container, host, or worker image."""
    override = (os.environ.get("HOODY_BROWSER_CONTAINER") or "").strip()
    containers: list[str] = []
    if override:
        containers = [override]
    else:
        _, out, _ = await _ssh_cmd(conn, ["docker", "ps", "--format", "{{.Names}}"], timeout=30)
        names = [n.strip() for n in out.splitlines() if n.strip()]
        preferred = [n for n in names if n == "agency-worker"]
        containers = preferred + [n for n in names if n != "agency-worker"]
    probe = "import playwright; print('ok')"
    for container in containers:
        for py in ("python3", "python"):
            code, out, _ = await _ssh_cmd(
                conn, ["docker", "exec", container, py, "-c", probe], timeout=20,
            )
            if code == 0 and "ok" in out:
                return ("docker", container, py)
    for py in ("python3", "python"):
        code, out, _ = await _ssh_cmd(conn, [py, "-c", probe], timeout=20)
        if code == 0 and "ok" in out:
            return ("host", None, py)
    image_override = (os.environ.get("HOODY_BROWSER_IMAGE") or "").strip()
    images = [img for img in (image_override, "agency-backend:worker", "agency-backend:latest") if img]
    for image in images:
        code, _, _ = await _ssh_cmd(conn, ["docker", "image", "inspect", image], timeout=20)
        if code != 0:
            continue
        for py in ("python3", "python"):
            code, out, _ = await _ssh_cmd(
                conn, ["docker", "run", "--rm", image, py, "-c", probe], timeout=60,
            )
            if code == 0 and "ok" in out:
                return ("docker_run", image, py)
    raise RuntimeError(
        "no Python with Playwright found on Hoody "
        f"(containers checked: {', '.join(containers) or 'none'}; host python3/python; "
        f"images: {', '.join(images) or 'none'})"
    )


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


async def _run_hoody_async(guarded: list[tuple[str, str, str | None]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    allowed = [(url, marker) for url, marker, reason in guarded if not reason]
    if not allowed:
        return out

    host_raw = (os.environ.get("HOODY_SSH_HOST") or "").strip()
    key_raw = (os.environ.get("HOODY_SSH_KEY") or "").strip().replace("\\n", "\n")
    host_key = (os.environ.get("HOODY_SSH_HOST_KEY") or "").strip()
    conn: Any = None
    try:
        import asyncssh

        user, host, port = _parse_ssh_target(host_raw)
        pattern = host if port == 22 else f"[{host}]:{port}"
        known_hosts = asyncssh.import_known_hosts(f"{pattern} {host_key}\n")
        conn = await asyncssh.connect(
            host, port=port, username=user,
            client_keys=[asyncssh.import_private_key(key_raw)],
            known_hosts=known_hosts, connect_timeout=20,
        )
        mode, container, py = await _pick_hoody_exec(conn)
        payload = base64.b64encode(
            json.dumps([{"url": u, "marker": m} for u, m in allowed]).encode("utf-8")
        ).decode("ascii")
        if mode == "docker":
            argv = ["docker", "exec", "-i", str(container), py, "-", payload]
        elif mode == "docker_run":
            argv = [
                "docker", "run", "--rm", "-i", "--shm-size=1g",
                str(container), py, "-", payload,
            ]
        else:
            argv = [py, "-", payload]
        code, stdout, stderr = await _ssh_cmd(
            conn, argv, timeout=900, stdin=_HOODY_SCRIPT.encode("utf-8"),
        )
        records = _parse_remote_output(stdout)
        tail = _scrub(stderr.strip()[:200]) if stderr else ""
        for url, marker in allowed:
            rec = records.get(url) or _base_record(url)
            if not rec.get("ok") and not rec.get("error") and (code != 0 or tail):
                rec["error"] = f"hoody script exit {code}: {tail}" if tail else f"hoody script exit {code}"
            if not rec.get("error"):
                rec["error"] = ""
            out[url] = rec
    except Exception as exc:  # noqa: BLE001 - report the backend failure per link
        message = _scrub(str(exc))[:300]
        for url, marker in allowed:
            rec = _base_record(url)
            rec["error"] = f"hoody browser unavailable: {message}"
            out[url] = rec
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
    return out


def _hoody_pages(
    guarded: list[tuple[str, str, str | None]], remote: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    for url, marker, reason in guarded:
        if reason:
            rec = _base_record(url)
            rec["error"] = f"refused by SSRF guard: {reason}"
            pages.append(_finish(rec, url, marker))
            continue
        rec = remote.get(url) or _base_record(url)
        rec.setdefault("cost_usd", 0.0)
        head = rec.pop("head", None)
        pages.append(_finish(rec, url, marker, head=head))
    return pages


# ---------------------------------------------------------------------------
# Shared helpers and backends table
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


def _build_response() -> dict[str, tuple[str, Callable[[str, str], dict[str, Any]]]]:
    return {
        "exa": (("EXA_API_KEY",), _read_exa),
        "browserbase": (("BROWSERBASE_API_KEY",), _read_browserbase),
        "browser_use": (("BROWSER_USE_API_KEY",), _read_browser_use),
    }


SINGLE_BACKENDS = _build_response()
BACKEND_NAMES = ("exa", "browserbase", "browser_use", "hoody_browser")


def run_backend(name: str, guarded: list[tuple[str, str, str | None]]) -> dict[str, Any]:
    """Run one backend over the guarded links and return its result block."""
    return asyncio.run(run_backend_async(name, guarded))


async def run_backend_async(name: str, guarded: list[tuple[str, str, str | None]]) -> dict[str, Any]:
    if name == "hoody_browser":
        required = ("HOODY_SSH_HOST", "HOODY_SSH_KEY", "HOODY_SSH_HOST_KEY")
        missing = [v for v in required if not (os.environ.get(v) or "").strip()]
        if missing:
            pages = []
            for url, marker, reason in guarded:
                rec = _base_record(url)
                rec["error"] = f"missing credentials: {', '.join(missing)}"
                pages.append(_finish(rec, url, marker))
            return {
                "status": "missing_credentials", "missing": missing,
                "cost_note": COST_NOTES[name], "summary": _summarize(pages), "pages": pages,
            }
        try:
            remote = await _run_hoody_async(guarded)
            pages = _hoody_pages(guarded, remote)
            return {
                "status": "ran", "missing": [],
                "cost_note": COST_NOTES[name], "summary": _summarize(pages), "pages": pages,
            }
        except Exception as exc:  # noqa: BLE001
            message = _scrub(str(exc))[:300]
            pages = []
            for url, marker, reason in guarded:
                rec = _base_record(url)
                rec["error"] = message
                pages.append(_finish(rec, url, marker))
            return {
                "status": "error", "error": message,
                "cost_note": COST_NOTES[name], "summary": _summarize(pages), "pages": pages,
            }

    if name not in SINGLE_BACKENDS:
        raise ValueError(f"unknown backend: {name}")
    required, adapter = SINGLE_BACKENDS[name]
    missing = [v for v in required if not (os.environ.get(v) or "").strip()]
    pages: list[dict[str, Any]] = []
    if missing:
        for url, marker, reason in guarded:
            rec = _base_record(url)
            rec["error"] = f"missing credentials: {', '.join(missing)}"
            pages.append(_finish(rec, url, marker))
        return {
            "status": "missing_credentials", "missing": missing,
            "cost_note": COST_NOTES[name], "summary": _summarize(pages), "pages": pages,
        }
    for url, marker, reason in guarded:
        if reason:
            rec = _base_record(url)
            rec["error"] = f"refused by SSRF guard: {reason}"
        else:
            try:
                rec = adapter(url, marker)
            except Exception as exc:  # noqa: BLE001
                rec = _base_record(url)
                rec["error"] = _scrub(str(exc))[:300]
        pages.append(_finish(rec, url, marker))
    return {
        "status": "ran", "missing": [],
        "cost_note": COST_NOTES[name], "summary": _summarize(pages), "pages": pages,
    }


def _print_summary(selected: list[str], results: dict[str, Any]) -> None:
    print(
        f"{'backend':16} {'read':>5} {'correct':>7} {'avg_s':>7} "
        f"{'cost_usd':>9}  note"
    )
    for name in selected:
        block = results["backends"][name]
        if block.get("status") == "missing_credentials":
            print(f"{name:16} missing credentials: {', '.join(block.get('missing', []))}")
            continue
        summary = block["summary"]
        print(
            f"{name:16} {summary['pages_read']:5d} {summary['pages_correct']:7d} "
            f"{summary['avg_time_s']:7.2f} {summary['total_cost_usd']:9.4f}  "
            f"{block['cost_note']}"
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
        results["backends"][name] = asyncio.run(run_backend_async(name, guarded))

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    _print_summary(selected, results)
    print(f"\nResults written to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
