"""agent/idea_sources.py — read what an outside idea links to, before it becomes a task.

Production 2026-12-26: evaluation tasks for releases and papers failed or guessed because
the agent could not read the link. GitHub pages open with thousands of characters of menus,
which fill the page reader's 6,000-character limit before the release notes start. Releases,
repositories and papers are read from their plain-text address here, and an idea whose link
cannot be read gets no task (tasks/portfolio_intake.py).
"""
from __future__ import annotations

import asyncio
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
_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="idea-source")

_RELEASE = re.compile(r"https?://github\.com/([\w.-]+)/([\w.-]+)/releases/tag/([\w.+-]+)/?")
_REPO = re.compile(r"https?://github\.com/([\w.-]+)/([\w.-]+)/?")
_PAPER = re.compile(r"https?://(?:www\.)?arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5}(?:v\d+)?)(?:\.pdf)?/?")
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_WORD = re.compile(r"[a-z0-9]{4,}")
_FILLER = frozenset({"evaluate", "released", "release", "show", "with", "from", "that", "this", "your", "about", "into"})


def _get(url: str, deadline: float) -> str:
    """The text at *url*: every hop checked against internal addresses (rule 14), bounded in size and time.

    Raises for a refused address, an error answer, or a page that is too large or too slow.
    """
    from agent.web_reach import pinned_transport, unsafe_target_reason

    with httpx.Client(headers={"User-Agent": "Mozilla/5.0 (compatible; idea-reader)"}, timeout=_STEP_TIMEOUT_SEC,
                      follow_redirects=False, transport=pinned_transport()) as client:
        for _ in range(_MAX_REDIRECTS + 1):
            if reason := unsafe_target_reason(url):
                raise ValueError(f"refused: {reason}")
            with client.stream("GET", url) as resp:
                if resp.is_redirect:
                    url = urljoin(url, resp.headers.get("location", ""))
                    continue
                resp.raise_for_status()
                body = bytearray()
                for chunk in resp.iter_bytes():
                    body += chunk
                    if len(body) > _MAX_BYTES or time.monotonic() > deadline:
                        raise ValueError("the page is too large or too slow")
                return body.decode(resp.encoding or "utf-8", "replace")
    raise ValueError("too many redirects")


def _release_notes(owner: str, repo: str, tag: str, deadline: float) -> str:
    data = json.loads(_get(f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}", deadline))
    body = str(data.get("body") or "").strip()
    if not body:
        return ""
    kind = "test version" if data.get("prerelease") else "final version"
    return f"{data.get('name') or tag} ({kind}, published {str(data.get('published_at') or '')[:10]})\n\n{body}"


def _readme(owner: str, repo: str, deadline: float) -> str:
    for name in ("README.md", "readme.md", "README.rst"):
        try:
            text = _get(f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/{name}", deadline)
        except httpx.HTTPStatusError:
            continue
        return _COMMENT.sub("", text)
    return ""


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
            text = re.sub(r"\s*\n\s*", "\n", main.get_text(separator="\n"))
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
