"""agent/idea_sources.py — read what an outside idea links to, before it becomes a task.

Production 2026-12-26: evaluation tasks for releases and papers failed or guessed because
the agent could not read the link. GitHub pages open with thousands of characters of menus,
which fill the page reader's 6,000-character limit before the release notes start. Releases,
repositories and papers are read from their plain-text address here, and an idea whose link
cannot be read gets no task (tasks/portfolio_intake.py).
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

log = logging.getLogger("qwen-proxy")

MAX_CHARS = 5000
READ_TIMEOUT_SEC = 45.0
_MIN_CHARS = 80

_RELEASE = re.compile(r"https?://github\.com/([\w.-]+)/([\w.-]+)/releases/tag/([\w.+-]+)/?")
_REPO = re.compile(r"https?://github\.com/([\w.-]+)/([\w.-]+)/?")
_PAPER = re.compile(r"https?://(?:www\.)?arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5}(?:v\d+)?)(?:\.pdf)?/?")
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_WORD = re.compile(r"[a-z0-9]{4,}")
_FILLER = frozenset({"evaluate", "released", "release", "show", "with", "from", "that", "this", "your", "about", "into"})


def _release_notes(reach: Any, owner: str, repo: str, tag: str) -> str:
    data = reach.safe_get(f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}").json()
    body = str(data.get("body") or "").strip()
    if not body:
        return ""
    kind = "test version" if data.get("prerelease") else "final version"
    return f"{data.get('name') or tag} ({kind}, published {str(data.get('published_at') or '')[:10]})\n\n{body}"


def _readme(reach: Any, owner: str, repo: str) -> str:
    text = reach.safe_get(f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/README.md").text
    return _COMMENT.sub("", text)


def _abstract(reach: Any, paper: str) -> str:
    from bs4 import BeautifulSoup

    feed = BeautifulSoup(reach.safe_get(f"https://export.arxiv.org/api/query?id_list={paper}").text, "html.parser")
    entry = feed.find("entry")
    title, summary = (entry.find("title"), entry.find("summary")) if entry else (None, None)
    if title is None or summary is None:
        return ""
    return f"{' '.join(title.get_text().split())}\n\nAbstract: {' '.join(summary.get_text().split())}"


def _about(title: str, text: str) -> bool:
    """The page has the title's words: a consent page or a bare site menu does not."""
    words = set(_WORD.findall(title.lower())) - _FILLER
    return not words or 2 * len(words & set(_WORD.findall(text.lower()))) >= len(words)


def _read(url: str, title: str) -> str:
    from agent.web_reach import get_web_reach

    reach = get_web_reach()
    if m := _RELEASE.fullmatch(url):
        text = _release_notes(reach, *m.groups())
    elif m := _PAPER.fullmatch(url):
        text = _abstract(reach, m[1])
    elif m := _REPO.fullmatch(url):
        text = _readme(reach, *m.groups())
    else:
        page = reach.fetch_page(url)
        text = str(page.get("text") or "") if page.get("ok") else ""
        if not _about(title, text):
            text = ""
    text = text.strip()
    return text[:MAX_CHARS] if len(text) >= _MIN_CHARS else ""


async def read_source(url: str, title: str = "") -> str:
    """What *url* says, as plain text for a prompt; '' when it cannot be read. Never raises."""
    if not url:
        return ""
    try:
        return await asyncio.wait_for(asyncio.to_thread(_read, url, title), READ_TIMEOUT_SEC)
    except Exception as exc:  # noqa: BLE001 - an unreadable link is an answer, not an error
        log.info("Idea source could not be read (%s): %s", type(exc).__name__, url[:200])
        return ""
