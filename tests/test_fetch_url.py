"""R11: a block, login or bot-check page must not count as a source.

Fetching a URL must recognise a reader error line, a block page, a login wall
or a bot check and go on to the next way of reading. If none works, the fetch
fails so the quick-note needs-source path runs. A long article that mentions
these words still counts as a source.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / ".github" / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


fu = _load("fetch_url")

REDDIT_BLOCK_PAGE = (
    "Whoa there, pardner!\n"
    "Your request has been blocked due to a network policy.\n"
    "Try logging in or creating an account here to get back to browsing.\n"
    + "Reddit navigation and help links. " * 18
)

LOGIN_WALL = (
    "Sign in to continue\n"
    "Create an account to continue to the full story.\n"
    "Already a subscriber? log in to read the rest of this article.\n"
    + "More from this publisher. " * 25
)

BOT_CHECK = (
    "Just a moment...\n"
    "Checking if the site connection is secure\n"
    "Verify you are human. Enable JavaScript and cookies to continue.\n"
    + "Cloudflare Ray ID: 8f2c1d3e4b5a. " * 20
)

READER_ERROR = (
    "Title: 403 Forbidden\n"
    "URL Source: https://example.com/article\n"
    "Warning: Target URL returned error 403: Forbidden\n\n"
    + "Navigation text that the reader returned with the error. " * 14
)

LONG_ARTICLE_ABOUT_403 = (
    "How to debug 403 Forbidden errors on your website\n\n"
    "A 403 Forbidden response means the server understood the request but will "
    "not complete it. In this guide we explain how to find the cause and fix it.\n\n"
    "Warning: Target URL returned error 403 is a common line in a reader log. "
    "Do not confuse it with the server's own response body. A login wall or a "
    "bot check can also cause this error. Access denied is the generic message.\n\n"
    + ("Real article paragraph about HTTP status codes and server rules. " * 30)
)


@pytest.mark.parametrize(
    "name,page",
    [
        ("reddit block page", REDDIT_BLOCK_PAGE),
        ("login wall", LOGIN_WALL),
        ("bot check", BOT_CHECK),
        ("reader error line", READER_ERROR),
    ],
)
def test_blocked_pages_are_not_sources(name: str, page: str) -> None:
    assert len(page) >= fu.MIN_CHARS, f"{name} fixture must be long enough to have passed before"
    assert fu.looks_blocked(page) is True
    assert fu.meaningful(page) is False


def test_long_article_about_403_errors_still_passes() -> None:
    assert len(LONG_ARTICLE_ABOUT_403) > fu.BLOCK_PAGE_MAX_CHARS
    assert fu.looks_blocked(LONG_ARTICLE_ABOUT_403) is False
    assert fu.meaningful(LONG_ARTICLE_ABOUT_403) is True


def test_short_real_text_still_too_short() -> None:
    assert fu.meaningful("A short page.") is False


def test_fetch_moves_to_next_strategy_when_direct_page_is_blocked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = tmp_path / "note_content.txt"
    monkeypatch.setattr(fu, "TARGET", "https://www.reddit.com/r/AI_Agents/comments/x/")
    monkeypatch.setattr(fu, "OUT_FILE", str(out))

    def fake_fetch(url: str, timeout: int = 30):
        if "r.jina.ai" in url:
            return ("Real article prose. " * 60, url, 200)
        return (f"<html><body><p>{REDDIT_BLOCK_PAGE}</p></body></html>", url, 200)

    monkeypatch.setattr(fu, "fetch", fake_fetch)
    fu.main()

    written = out.read_text()
    assert "Real article prose." in written
    assert "pardner" not in written


def test_fetch_fails_when_every_strategy_is_blocked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = tmp_path / "note_content.txt"
    monkeypatch.setattr(fu, "TARGET", "https://example.com/blocked")
    monkeypatch.setattr(fu, "OUT_FILE", str(out))

    def fake_fetch(url: str, timeout: int = 30):
        return (f"<html><body><p>{LOGIN_WALL}</p></body></html>", url, 200)

    monkeypatch.setattr(fu, "fetch", fake_fetch)
    with pytest.raises(SystemExit) as exc:
        fu.main()
    assert exc.value.code == 2
    assert not out.exists()
