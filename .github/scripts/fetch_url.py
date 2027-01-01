from __future__ import annotations

"""
Multi-strategy URL content fetcher for process-quick-note workflow.

Exit codes:
  0 — success, content written to /tmp/note_content.txt
  2 — all strategies exhausted, URL inaccessible
  1 — bad args / unexpected error
"""


import os
import re
import sys
import urllib.parse
import urllib.request

TARGET = sys.argv[1] if len(sys.argv) > 1 else ""
OUT_FILE = "/tmp/note_content.txt"  # nosec: B108
MIN_CHARS = 500

#: R12 — how much of the page is passed to the planner. A longer page is cut
#: here and the output file records how much of the whole page was read, so
#: the plan can state it and cannot claim that nothing is missing.
MAX_SOURCE_CHARS = 24_000

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def fetch(url: str, timeout: int = 30) -> tuple[str | None, str, object]:
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return None, url, f"unsupported scheme: {parsed.scheme}"
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as r:  # nosec: B310
            return r.read().decode("utf-8", errors="replace"), r.geturl(), r.status
    except Exception as exc:
        return None, url, str(exc)


def strip_html(html: str) -> str:
    # Use an HTML parser for tag stripping instead of regex to avoid ReDoS
    try:
        from html.parser import HTMLParser
        class _TagStripper(HTMLParser):
            def __init__(self):
                super().__init__()
                self._parts = []
                self._skip_tags = {"script", "style", "nav", "footer", "header"}
                self._skip_depth = 0
                self._skip_tag = None
            def handle_starttag(self, tag, attrs):
                if tag in self._skip_tags:
                    self._skip_depth += 1
                    self._skip_tag = tag
                else:
                    self._parts.append(" ")
            def handle_endtag(self, tag):
                if self._skip_tag == tag and self._skip_depth > 0:
                    self._skip_depth -= 1
                    if self._skip_depth == 0:
                        self._skip_tag = None
                else:
                    self._parts.append(" ")
            def handle_data(self, data):
                if self._skip_depth == 0:
                    self._parts.append(data)
            def get_text(self):
                return "".join(self._parts)
        stripper = _TagStripper()
        stripper.feed(html)
        text = stripper.get_text()
    except Exception:
        text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"[ \t]+", " ", text)
    # Boilerplate is removed before the length check so a page that is nothing
    # but navigation fails `meaningful()` and falls through to the next strategy.
    return strip_boilerplate(text)


def extract_real_url(html: str) -> str | None:
    for pat in [
        r'<meta[^>]+property=["\']og:url["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:url["\']',
        r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']([^"\']+)["\']',
        r'<meta[^>]+http-equiv=["\']refresh["\'][^>]+content=["\'][^;]+;\s*url=([^"\']+)["\']',
    ]:
        m = re.search(pat, html, re.IGNORECASE)
        if m:
            candidate = m.group(1).strip()
            if candidate.startswith("http"):
                return candidate
    return None


#: Site chrome that survives tag-stripping because it does not live in
#: script/style/nav/footer/header tags. Matched case-insensitively against a
#: whole stripped line, so it can never truncate a line of real prose.
CHROME_LINES = {
    "skip to content", "sign in", "sign up", "search", "search gists",
    "search code, repositories, users, issues, pull requests...",
    "dismiss alert", "{{ message }}", "toggle navigation", "menu", "close",
    "you must be signed in to star a gist", "you must be signed in to fork a gist",
    "show gist options", "download zip", "star", "fork", "embed", "share",
    "select an option", "raw", "no results found", "learn more about clone urls",
    "clone via https", "clone using the web url", "instantly share code, notes, and snippets",
    "embed this gist in your website", "copy sharable link for this gist",
    "cookie preferences", "terms", "privacy", "about", "blog", "contact github",
    "reload to refresh your session", "created", "footer",
}

#: Prefixes whose whole line is chrome regardless of the trailing text.
CHROME_PREFIXES = (
    "you signed in with another tab",
    "you signed out in another tab",
    "you switched accounts on another tab",
    "clone this repository at",
    "save ",
)

#: Only short lines are eligible for de-duplication. Real prose repeating
#: verbatim at this length is vanishingly rare; nav blocks repeat constantly.
MAX_DEDUPE_LINE = 120


def strip_boilerplate(text: str) -> str:
    """Drop site navigation chrome and repeated nav blocks from stripped text.

    A fetch is capped at MAX_SOURCE_CHARS before it reaches the LLM. On a GitHub gist
    roughly a quarter of that budget was nav furniture ("Sign in", "You must be
    signed in to star a gist", the embed block rendered twice), which pushed the
    actual article out of the window and left the model planning from the title.

    Conservative by construction: a line is removed only on an exact match
    against the chrome list, a known chrome prefix, or as the second-or-later
    occurrence of a short duplicate line. Long-form content is never touched.
    """
    seen: dict[str, int] = {}
    kept: list[str] = []
    for line in text.splitlines():
        # Sites render nav labels with non-breaking spaces ("Sign\xa0in"), which
        # would defeat an exact match, so normalise every Unicode space first.
        stripped = re.sub(r"\s+", " ", line).strip()
        if not stripped:
            continue
        lowered = stripped.lower()
        # Trailing punctuation varies between templates for the same nav label.
        key = lowered.rstrip(" .")
        if key in CHROME_LINES or lowered.startswith(CHROME_PREFIXES):
            continue
        if len(stripped) <= MAX_DEDUPE_LINE:
            seen[lowered] = seen.get(lowered, 0) + 1
            if seen[lowered] > 1:
                continue
        kept.append(stripped)
    return "\n".join(kept)


def _github_fetch_text(url: str) -> str | None:
    """GET for github_source: token-authenticated on the API host when a
    workflow token is present (60 req/h unauthenticated is easy to exhaust)."""
    headers = {"User-Agent": HEADERS["User-Agent"]}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"
        headers["Accept"] = "application/vnd.github+json"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as r:  # nosec: B310 - fixed GitHub hosts
            return r.read().decode("utf-8", errors="replace")
    except Exception:
        return None


#: A block, login or bot-check page is short. A longer page is treated as real
#: content even when it mentions these words, so an article about 403 errors or
#: login walls still counts as a source.
BLOCK_PAGE_MAX_CHARS = 1500

#: A reader's own warning at the top of the text when the target returned an
#: error. Checked only in the first lines, never in article prose.
READER_ERROR_LINE = re.compile(
    r"^(?:warning:\s*)?target url returned error \d{3}(?::[^\n]*)?$", re.IGNORECASE
)

#: Phrases that identify a block page, a login wall or a bot check. Checked
#: only on short pages, below BLOCK_PAGE_MAX_CHARS.
BLOCK_PAGE_PHRASES = (
    # Reddit network block page
    "whoa there, pardner",
    "your request has been blocked due to a network policy",
    "you've been blocked by network security",
    # Cloudflare and other bot checks
    "just a moment...",
    "checking if the site connection is secure",
    "checking your browser before accessing",
    "enable javascript and cookies to continue",
    "verify you are human",
    "verify that you are human",
    "are you a robot",
    "complete the security check",
    "please complete the captcha",
    "confirm you are not a robot",
    "access to this page has been denied",
    "attention required! | cloudflare",
    # Login walls and paywalls
    "sign in to continue",
    "log in to continue",
    "sign in to keep reading",
    "log in to keep reading",
    "sign in to read",
    "log in to read",
    "please log in to read",
    "please sign in to read",
    "you must be logged in to",
    "you must be signed in to",
    "create an account to continue",
    "already a subscriber? log in",
    "subscribe to continue reading",
    "this content is for subscribers",
    "this article is for subscribers",
    "join to unlock",
    # Access errors
    "403 forbidden",
    "access denied",
)


def looks_blocked(text: str) -> bool:
    """Return True when *text* is a block, login wall or bot check, not a source.

    Two signals keep a real article that mentions these words passing:
    * a reader warning line at the very top of the text, outside any prose;
    * a block phrase on a short page (below BLOCK_PAGE_MAX_CHARS chars).
    """
    head_lines = [line.strip() for line in text[:500].splitlines() if line.strip()][:6]
    if any(READER_ERROR_LINE.match(line) for line in head_lines):
        return True
    compact = re.sub(r"\s+", " ", text.lower())
    if len(compact) < BLOCK_PAGE_MAX_CHARS:
        return any(phrase in compact for phrase in BLOCK_PAGE_PHRASES)
    return False


def meaningful(text: str) -> bool:
    return len(text) >= MIN_CHARS and not looks_blocked(text)


def write_output(
    path: str, target: str, text: str, final_url: str | None = None
) -> tuple[int, int, bool]:
    """Write the read text and its coverage to *path*; return (read, total, partial)."""
    total = len(text)
    read = min(total, MAX_SOURCE_CHARS)
    partial = read < total
    lines = [f"Source URL: {target}"]
    if final_url:
        lines.append(f"Fetched from: {final_url}")
    lines.append(f"Source length: {total} chars")
    lines.append(
        f"Source read: {read} chars "
        f"({'partial - the rest was not read' if partial else 'full'})"
    )
    with open(path, "w") as f:  # nosec: B603
        f.write("\n".join(lines) + "\n\n" + text[:MAX_SOURCE_CHARS])
    return read, total, partial


def main() -> None:
    if not TARGET:
        print("ERROR: no URL argument", file=sys.stderr)
        sys.exit(1)

    html: str | None = None
    final_url = TARGET
    status: object = None

    # Strategy 0 — video transcript. A YouTube watch page strips down to nav
    # chrome and a title, so every other strategy returns a page that contains
    # none of what was actually said. Runs first, and only for video hosts.
    try:
        import video_transcript

        if video_transcript.is_video_url(TARGET):
            print(f"[fetch] Strategy 0 — video transcript: {TARGET}")
            transcript = video_transcript.fetch_transcript(TARGET)
            if meaningful(transcript):
                read, total, _partial = write_output(OUT_FILE, TARGET, transcript)
                print(f"[fetch] OK — transcript, read {read} of {total} chars")
                return
            print("[fetch] No transcript available — falling through to page fetch")
    except ImportError:
        print("[fetch] video_transcript unavailable — skipping transcript strategy")

    # Strategy 0b — GitHub repository / file. A repo page strips to nav chrome
    # and every HTML fallback failed on it (#1569, #1570), so read the README
    # and metadata through the API and raw host instead.
    try:
        import github_source

        if github_source.is_github_source(TARGET):
            print(f"[fetch] Strategy 0b — GitHub source: {TARGET}")
            source = github_source.fetch_github_source(TARGET, _github_fetch_text)
            if meaningful(source):
                read, total, _partial = write_output(OUT_FILE, TARGET, source)
                print(f"[fetch] OK — GitHub source, read {read} of {total} chars")
                return
            print("[fetch] GitHub source unreadable — falling through to page fetch")
    except ImportError:
        print("[fetch] github_source unavailable — skipping GitHub strategy")

    # Strategy 1 — direct fetch
    print(f"[fetch] Strategy 1 — direct: {TARGET}")
    html, final_url, status = fetch(TARGET)
    text = strip_html(html) if html else ""

    # Strategy 2 — follow og:url / canonical (redirect-wrapper pages)
    if html and not meaningful(text):
        real = extract_real_url(html)
        if real and real != TARGET:
            print(f"[fetch] Strategy 2 — resolved canonical URL: {real}")
            html2, final_url2, status2 = fetch(real)
            text2 = strip_html(html2) if html2 else ""
            if meaningful(text2):
                html, final_url, status, text = html2, final_url2, status2, text2

    # Strategy 3 — Jina AI Reader (renders JavaScript; works for SPAs, X.com, etc.)
    if not meaningful(text):
        jina_url = "https://r.jina.ai/" + TARGET
        print(f"[fetch] Strategy 3 — Jina AI Reader: {jina_url}")
        html3, final_url3, status3 = fetch(jina_url, timeout=45)
        if html3:
            text3 = strip_html(html3) if "<html" in html3.lower() else html3
            if meaningful(text3):
                html, final_url, status, text = html3, final_url3, status3, text3

    # Strategy 4 — Nitter mirror (x.com / twitter.com only)
    if not meaningful(text) and re.search(r"https?://(x|twitter)\.com", TARGET):
        nitter = re.sub(r"https?://(x|twitter)\.com", "https://nitter.net", TARGET)
        print(f"[fetch] Strategy 4 — Nitter: {nitter}")
        html4, final_url4, status4 = fetch(nitter)
        text4 = strip_html(html4) if html4 else ""
        if meaningful(text4):
            html, final_url, status, text = html4, final_url4, status4, text4

    # Strategy 5 — Google Cache
    if not meaningful(text):
        cache_url = (
            "https://webcache.googleusercontent.com/search?q=cache:"
            + urllib.parse.quote(TARGET, safe="")
        )
        print(f"[fetch] Strategy 5 — Google Cache: {cache_url}")
        html, final_url, status = fetch(cache_url)
        text = strip_html(html) if html else ""

    # Strategy 6 — Wayback Machine
    if not meaningful(text):
        wb_url = "https://web.archive.org/web/" + urllib.parse.quote(TARGET, safe="")
        print(f"[fetch] Strategy 6 — Wayback Machine: {wb_url}")
        html, final_url, status = fetch(wb_url)
        text = strip_html(html) if html else ""

    if not meaningful(text):
        print(
            f"ERROR: Could not read meaningful content from {TARGET} "
            f"(got {len(text)} chars after all fallbacks; blocked, login or "
            f"bot-check page, or too short). Last status: {status}",
            file=sys.stderr,
        )
        sys.exit(2)

    read, total, partial = write_output(OUT_FILE, TARGET, text, final_url)
    print(
        f"[fetch] OK — read {read} of {total} chars from {final_url}"
        f"{' (partial - the rest was not read)' if partial else ''}"
    )


if __name__ == "__main__":
    main()
