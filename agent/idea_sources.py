"""agent/idea_sources.py — read what an outside idea links to, before it becomes a task.

Production 2026-12-26: evaluation tasks for releases and papers failed or guessed because
the agent could not read the link. GitHub pages open with thousands of characters of menus,
which fill the page reader's 6,000-character limit before the release notes start. Releases,
repositories and papers are read from their plain-text address here, and an idea whose link
cannot be read gets no task (tasks/portfolio_intake.py).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin

import httpx

log = logging.getLogger("qwen-proxy")

MAX_CHARS = 5000
READ_TIMEOUT_SEC = 30.0
_STEP_TIMEOUT_SEC = 10.0
_MAX_BYTES = 2_000_000
_MAX_REDIRECTS = 5
_MIN_CHARS = 80
# Its own threads: the pages are anybody's, and one that never finishes must not hold up the server's.
_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="idea-source")

_RELEASE = re.compile(r"https?://github\.com/([\w.-]+)/([\w.-]+)/releases/tag/([\w.+-]+)/?")
_REPO = re.compile(r"https?://github\.com/([\w.-]+)/([\w.-]+)/?")
_PAPER = re.compile(r"https?://(?:www\.)?arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5}(?:v\d+)?)(?:\.pdf)?/?")
_WORD = re.compile(r"[a-z0-9]{4,}")
_FILLER = frozenset({"evaluate", "released", "release", "show", "with", "from", "that", "this", "your", "about", "into"})


async def _fetch(url: str) -> str:
    from agent.web_reach import pinned_async_transport, unsafe_target_reason

    async with httpx.AsyncClient(headers={"User-Agent": "Mozilla/5.0 (compatible; idea-reader)"},
                                 timeout=_STEP_TIMEOUT_SEC, follow_redirects=False,
                                 transport=pinned_async_transport()) as client:
        for _ in range(_MAX_REDIRECTS + 1):
            if reason := unsafe_target_reason(url):
                raise ValueError(f"refused: {reason}")
            async with client.stream("GET", url) as resp:
                if resp.is_redirect:
                    url = urljoin(url, resp.headers.get("location", ""))
                    continue
                resp.raise_for_status()
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) > _MAX_BYTES:
                        raise ValueError("the page is too large")
                return body.decode(resp.encoding or "utf-8", "replace")
    raise ValueError("too many redirects")


def _get(url: str, deadline: float) -> str:
    """The text at *url*: every hop checked against internal addresses (rule 14), bounded in size and time.

    Raises for a refused address, an error answer, or a page that is too large or too slow. It runs in a
    loop of its own, so that a server that trickles even its headers is cut off at the deadline.
    """
    try:
        return asyncio.run(asyncio.wait_for(_fetch(url), max(0.0, deadline - time.monotonic())))
    except TimeoutError as exc:
        raise ValueError("the page is too slow") from exc


def _without_comments(text: str) -> str:
    """*text* without HTML comments; not a regular expression, which hostile text can stall."""
    kept, at = [], 0
    while (start := text.find("<!--", at)) >= 0 and (end := text.find("-->", start + 4)) >= 0:
        kept.append(text[at:start])
        at = end + 3
    return "".join(kept) + text[at:]


def _release_notes(owner: str, repo: str, tag: str, deadline: float) -> str:
    data = json.loads(_get(f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}", deadline))
    body = str(data.get("body") or "").strip()
    if not body:
        return ""
    kind = "test version" if data.get("prerelease") else "final version"
    return f"{data.get('name') or tag} ({kind}, published {str(data.get('published_at') or '')[:10]})\n\n{body}"


def _readme(owner: str, repo: str, deadline: float) -> str:
    try:
        text = _get(f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/README.md", deadline)
    except httpx.HTTPStatusError:  # another name or folder: GitHub knows which one it shows
        data = json.loads(_get(f"https://api.github.com/repos/{owner}/{repo}/readme", deadline))
        text = base64.b64decode(data.get("content") or "").decode("utf-8", "replace")
    return _without_comments(text)


def _abstract(paper: str, deadline: float) -> str:
    from bs4 import BeautifulSoup

    feed = BeautifulSoup(_get(f"https://export.arxiv.org/api/query?id_list={paper}", deadline), "html.parser")
    entry = feed.find("entry")
    title, summary = (entry.find("title"), entry.find("summary")) if entry else (None, None)
    if title is None or summary is None:
        return ""
    return f"{' '.join(title.get_text().split())}\n\nAbstract: {' '.join(summary.get_text().split())}"


def _article(url: str, title: str, deadline: float) -> str:
    """The text of a web page about *title*: read directly, else through the Jina reader (pages built by scripts)."""
    from agent.web_reach import unsafe_target_reason
    from bs4 import BeautifulSoup

    if unsafe_target_reason(url):
        return ""
    for address in (url, f"https://r.jina.ai/{url}"):
        try:
            text = _get(address, deadline)
        except (ValueError, httpx.HTTPError) as exc:
            log.debug("idea source: %s: %s", address[:200], exc)
            continue
        if address == url:
            soup = BeautifulSoup(text, "html.parser")
            for tag in soup(["script", "style", "nav", "footer", "header"]):
                tag.decompose()
            main = soup.select_one(".markdown-body, article, main") or soup
            text = "\n".join(filter(None, map(str.strip, main.get_text(separator="\n").splitlines())))
        elif "Warning: Target URL returned error" in text[:1000]:
            continue  # the reader answers 200 with the site's error page
        if len(text.strip()) >= _MIN_CHARS and _about(title, text):
            return text
    return ""


def _about(title: str, text: str) -> bool:
    """The page has the title's words: a consent page or a bare site menu does not."""
    words = set(_WORD.findall(title.lower())) - _FILLER
    if not words:  # a title in another script
        return title.strip().lower() in text.lower()
    return 2 * len(words & set(_WORD.findall(text.lower()))) >= len(words)


def _read(url: str, title: str) -> str:
    deadline = time.monotonic() + READ_TIMEOUT_SEC
    if m := _RELEASE.fullmatch(url):
        text = _release_notes(*m.groups(), deadline)
    elif m := _PAPER.fullmatch(url):
        text = _abstract(m[1], deadline)
    elif m := _REPO.fullmatch(url):
        text = _readme(*m.groups(), deadline)
    else:
        text = _article(url, title, deadline)
    text = text.strip()
    return text[:MAX_CHARS] if len(text) >= _MIN_CHARS else ""


async def read_source(url: str, title: str = "") -> str:
    """What *url* says, as plain text for a prompt; '' when it cannot be read. Never raises."""
    if not url:
        return ""
    try:
        reading = asyncio.get_running_loop().run_in_executor(_POOL, _read, url, title)
        return await asyncio.wait_for(reading, READ_TIMEOUT_SEC)
    except Exception as exc:  # noqa: BLE001 - an unreadable link is an answer, not an error
        log.info("Idea source could not be read (%s): %s", type(exc).__name__, url[:200])
        return ""
