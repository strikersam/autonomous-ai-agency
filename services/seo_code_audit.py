"""services/seo_code_audit.py — the deeper half of an audit: the site's source code.

Given a public GitHub repository, this finds the files and lines behind what the crawl saw,
problems the crawl cannot see, and proposes patches. The repository belongs to a customer, so
it is untrusted input: it is cloned with no credentials, symlinks, hooks or submodules into a
temporary directory, only read (nothing in it runs), and deleted afterwards. Reading happens in
a separate process (this module's ``__main__``) with a time limit and an empty environment: a
file made to slow down a regular expression would otherwise stop the whole server.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import httpx
from pydantic import BaseModel, Field

from models.seo_audit import SeoAuditReport, SeoFixRequest
from packages.config.storefront_settings import git_network_env
from services.seo_checks import list_checks
from services.seo_fixer import _SKIP_DIRS, run_fixes

log = logging.getLogger("qwen-proxy")

_REPO_RE = re.compile(r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?")
_MAX_REPO_MB = 300
_MAX_FILES = 5000
_MAX_BYTES = 512_000
_MAX_PER_CHECK = 25
_MAX_PATCHES = 12
_CLONE_TIMEOUT_S = 120
_READ_TIMEOUT_S = 60
_NOT_SHIPPED = _SKIP_DIRS | {"test", "tests", "__tests__", "__mocks__", "e2e", "fixtures", "examples", ".github"}
_MARKUP = {".html", ".htm", ".jsx", ".tsx", ".vue", ".svelte", ".astro", ".php", ".erb", ".hbs", ".ejs",
           ".liquid", ".twig", ".njk", ".mdx", ".js", ".ts", ".mjs"}
_HEADER_FILES = {"_headers", "vercel.json", "netlify.toml", "nginx.conf", ".htaccess", "next.config.js",
                 "next.config.mjs", "next.config.ts"}
_SERVER_RENDERED = re.compile(r'"(?:next|nuxt|astro|gatsby|@remix-run/[\w-]+|@sveltejs/kit|@angular/ssr)"\s*:')
_SITE_FILES = {"robots.txt": "geo_missing_robots_txt", "sitemap.xml": "geo_missing_sitemap",
               "llms.txt": "geo_missing_llms_txt"}
# Patches that are right without knowing how a file maps to a public address. Canonical links,
# sitemaps and descriptions are left out: guessed from file paths, they can hurt a ranking.
_SAFE_PATCHES = ["image_missing_alt_attribute", "image_missing_size_attributes",
                 "security_unsafe_cross_origin_links", "security_protocol_relative_resources",
                 "validation_missing_lang", "validation_missing_charset", "validation_missing_viewport",
                 "security_missing_hsts", "security_missing_csp", "security_missing_x_content_type_options",
                 "security_missing_x_frame_options", "security_missing_referrer_policy"]
_HEADERS_NOTE = (
    "Security headers for all responses. Test on a copy of the site first: Content-Security-Policy blocks "
    "every script, font and embed it does not list, such as analytics or a booking widget.")
# A block comment counts only at the start of a line or in JSX braces: accept="image/*" is not one.
_COMMENT_OPEN = re.compile(r"<!--|(?:^[ \t]*|\{[ \t]*)/\*|^[ \t]*//", re.MULTILINE)
_EXTRA = {
    "code_client_only_rendering": (
        "Rendering: Page Is Empty Without JavaScript", "high",
        "The HTML holds an empty container that JavaScript fills in. Many AI crawlers do not run "
        "JavaScript, so they see no content. Render or pre-render public pages on the server."),
    "code_file_not_served": (
        "Deployment: File Is in the Code but Not on the Site", "high",
        "The file exists in the repository but the live site does not serve it. Check the build "
        "output directory and the hosting rewrite rules."),
}


class CodeAuditError(Exception):
    """The repository could not be read. The message is safe to show."""


class CodeFinding(BaseModel):
    """One problem at one place in the source."""

    check_code: str
    name: str
    priority: str
    file: str
    line: int = 0
    snippet: str = ""
    how_to_fix: str
    seen_live: bool = Field(description="The crawl of the live site reported the same check")


class CodePatch(BaseModel):
    """A proposed change. Nothing is written to the customer's repository."""

    file: str
    description: str
    diff: str


class CodeAudit(BaseModel):
    """What the source of one site showed."""

    repo: str
    files_scanned: int
    truncated: bool = False
    findings: list[CodeFinding] = Field(default_factory=list)
    patches: list[CodePatch] = Field(default_factory=list)


def parse_repo(url: str) -> str:
    """``owner/name`` of a GitHub repository URL; raises ``ValueError`` for anything else."""
    match = _REPO_RE.fullmatch(url.strip())
    if not match or set(match[2]) <= {"."}:
        raise ValueError("Use a GitHub repository address like https://github.com/owner/name")
    return f"{match[1]}/{match[2]}"


async def _require_small_public(repo: str) -> None:
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            reply = await client.get(f"https://api.github.com/repos/{repo}",
                                     headers={"Accept": "application/vnd.github+json"})
        data = reply.json() if reply.status_code == 200 else {}
    except (httpx.HTTPError, ValueError) as exc:
        raise CodeAuditError("GitHub could not be reached.") from exc
    if reply.status_code in (301, 404):
        raise CodeAuditError("The repository was not found. Private repositories are not supported yet.")
    if reply.status_code != 200:
        raise CodeAuditError("GitHub refused the request; try again later.")
    if data.get("private"):  # reachable only through a credential added on the way out
        raise CodeAuditError("Private repositories are not supported yet.")
    if int(data.get("size") or 0) > _MAX_REPO_MB * 1024:
        raise CodeAuditError(f"The repository is larger than {_MAX_REPO_MB} MB.")


async def _run(*args: str, env: dict[str, str], timeout: float, stdin: bytes = b"") -> tuple[int, bytes, bytes]:
    """Run a command that never outlives this call; raises ``TimeoutError``."""
    proc = await asyncio.create_subprocess_exec(
        *args, env=env, cwd=Path(__file__).resolve().parent.parent,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=timeout)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return proc.returncode or 0, out, err


async def _clone(repo: str, dest: Path) -> None:
    env = {"PATH": os.defpath, "HOME": str(dest.parent), "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1",
           **git_network_env()}
    try:
        status, _, err = await _run(
            "git", "-c", "core.symlinks=false", "-c", f"core.hooksPath={os.devnull}",
            "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
            "clone", "--quiet", "--depth", "1", "--no-tags", "--single-branch",
            f"https://github.com/{repo}.git", str(dest), env=env, timeout=_CLONE_TIMEOUT_S)
    except TimeoutError as exc:
        raise CodeAuditError("Copying the repository took too long.") from exc
    if status:
        log.warning("code audit: clone failed: %s", err.decode("utf-8", "replace")[-200:])
        raise CodeAuditError("The repository could not be copied.")


async def _read(root: Path, repo: str, live: SeoAuditReport) -> CodeAudit:
    try:
        status, out, err = await _run(
            sys.executable, "-m", "services.seo_code_audit", str(root), repo,
            env={"PATH": os.defpath, "PYTHONIOENCODING": "utf-8"}, timeout=_READ_TIMEOUT_S,
            stdin=live.model_dump_json().encode())
    except TimeoutError as exc:
        raise CodeAuditError("Reading the source code took too long.") from exc
    if status:
        log.warning("code audit: reading failed: %s", err.decode("utf-8", "replace")[-500:])
        raise CodeAuditError("The source code could not be read.")
    return CodeAudit.model_validate_json(out)


async def audit_repository(repo_url: str, live: SeoAuditReport) -> CodeAudit:
    """Clone, read and delete the repository behind *live*; raises :class:`CodeAuditError`."""
    repo = parse_repo(repo_url)
    await _require_small_public(repo)
    with tempfile.TemporaryDirectory(prefix="code-audit-", ignore_cleanup_errors=True) as tmp:
        dest = Path(tmp) / "repo"
        await _clone(repo, dest)
        return await _read(dest, repo, live)


def _without_comments(text: str) -> str:
    """Blank out comments, keeping every offset and line number."""
    parts, at, unclosed = [], 0, set()
    while match := _COMMENT_OPEN.search(text, at):
        close = {"--": "-->", "/*": "*/", "//": "\n"}[match[0][-2:]]
        end = -1 if close in unclosed else text.find(close, match.end())
        parts.append(text[at:match.start()])
        if end < 0 and close != "\n":
            unclosed.add(close)  # never searched for again, so a hostile file stays linear
            parts.append(match[0])
            at = match.end()
            continue
        stop = len(text) if end < 0 else end + (0 if close == "\n" else len(close))
        parts.append(re.sub(r"[^\n]", " ", text[match.start():stop]))
        at = stop
    return "".join([*parts, text[at:]])


def _files(root: Path) -> Iterator[Path]:
    for folder, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _NOT_SHIPPED)
        for name in sorted(names):
            if (Path(name).suffix.lower() in _MARKUP or name in _HEADER_FILES) and not re.search(
                    r"\.(test|spec|stories|min|config)\.", name.replace("next.config", "next")):
                yield Path(folder) / name


def _tags(text: str, names: str) -> Iterator[tuple[int, str]]:
    """Opening tags as ``(offset, source)``, with ``>`` inside JSX braces or quotes kept."""
    opening, at = re.compile(rf"<(?:{names})(?=[\s/>])", re.IGNORECASE), 0
    while match := opening.search(text, at):
        depth, quote, at = 0, "", match.end()
        for i in range(match.end(), min(len(text), match.end() + 3000)):
            char, at = text[i], i
            if quote:
                quote = "" if char == quote else quote
            elif char in "\"'`":
                quote = char
            elif char in "{}":
                depth += 1 if char == "{" else -1
            elif char == ">" and depth <= 0:
                yield match.start(), text[match.start():i + 1]
                break
            elif char == "<" and depth <= 0:  # the tag never closed; read on from here
                break


def _attr(tag: str, name: str) -> str | None:
    """An attribute's literal value; ``None`` when absent, ``"{"`` when it is an expression."""
    match = re.search(
        rf"(?<=\s)(:|v-bind:)?{name}(?![\w-])(?:\s*=\s*(\"[^\"]*\"|'[^']*'|\{{))?", tag, re.IGNORECASE)
    if not match:
        return None
    return "{" if match[1] or match[2] == "{" else (match[2] or "").strip("\"'")


def _tag_problems(text: str) -> Iterator[tuple[int, str]]:
    for at, tag in _tags(text, "img"):
        if "{..." not in tag and _attr(tag, "alt") is None:
            yield at, "image_missing_alt_attribute"
    for at, tag in _tags(text, "a"):
        rel = _attr(tag, "rel")
        if "{..." not in tag and _attr(tag, "target") == "_blank" and rel != "{" and not re.search(
                "noopener|noreferrer", rel or "", re.IGNORECASE):
            yield at, "security_unsafe_cross_origin_links"
    for at, tag in _tags(text, "img|script|iframe|source|video|audio"):
        if (_attr(tag, "src") or "").lower().startswith("http://"):
            yield at, "security_mixed_content"
    for at, tag in _tags(text, "a|img|script|iframe|link"):
        if re.match(r"https?://(localhost|127\.0\.0\.1)\b", _attr(tag, "href") or _attr(tag, "src") or ""):
            yield at, "links_localhost_or_dev"
    for at, tag in _tags(text, "meta"):
        if (_attr(tag, "name") or "").lower() in {"robots", "googlebot"} and "noindex" in (
                _attr(tag, "content") or "").lower():
            yield at, "directive_noindex"


def _document_problems(text: str, server_rendered: bool) -> Iterator[tuple[int, str]]:
    root = next(_tags(text, "html"), None)
    if root is None or "<body" not in text.lower():
        return
    if _attr(root[1], "lang") is None:
        yield root[0], "validation_missing_lang"
    if not re.search(r"<title[\s>]", text, re.IGNORECASE):
        yield root[0], "title_missing"
    empty = re.search(r"<div\s+id=[\"'](?:root|app)[\"']\s*>\s*</div>", text, re.IGNORECASE)
    if empty and not server_rendered:
        yield empty.start(), "code_client_only_rendering"


def _config_problems(text: str) -> Iterator[tuple[int, str]]:
    for match in re.finditer(r"X-Robots-Tag[^\n]{0,80}(?:\n[^\n]{0,80})?noindex", text, re.IGNORECASE):
        yield match.start(), "directive_noindex"


def _finding(code: str, file: str, live_codes: set[str], line: int = 0, snippet: str = "") -> CodeFinding:
    if code in _EXTRA:
        name, priority, fix = _EXTRA[code]
    else:
        check = next(c for c in list_checks() if c.code == code)
        name, priority, fix = check.name, check.priority, check.how_to_fix
    return CodeFinding(check_code=code, name=name, priority=priority, how_to_fix=fix, file=file,
                       line=line, snippet=snippet[:160], seen_live=code in live_codes)


def _site_file_findings(files: set[str], live: SeoAuditReport) -> Iterator[CodeFinding]:
    """Files the repository ships that the live site does not."""
    missing = {row.check_code for row in live.rows}
    for name, code in _SITE_FILES.items():
        shipped = sorted(f for f in files if f in {name, f"public/{name}", f"static/{name}"}
                         or f.endswith(f"/public/{name}"))
        if shipped and code in missing:
            yield _finding("code_file_not_served", shipped[0], {"code_file_not_served"})


def scan(root: Path, repo: str, live: SeoAuditReport) -> CodeAudit:
    """Read the checkout at *root*. The server calls it through :func:`_read`."""
    live_codes = {row.check_code for row in live.rows}
    server_rendered = any(
        _SERVER_RENDERED.search(p.read_text("utf-8", "replace")) for p in [*root.glob("package.json"),
                                                                          *root.glob("*/package.json")])
    findings: list[CodeFinding] = []
    counts: dict[str, int] = {}
    scanned, truncated = 0, False
    for path in _files(root):
        if scanned >= _MAX_FILES:
            truncated = True
            break
        if path.stat().st_size > _MAX_BYTES:
            continue
        scanned += 1
        text = _without_comments(path.read_text("utf-8", "replace"))
        rel = path.relative_to(root).as_posix()
        problems = _config_problems(text) if path.name in _HEADER_FILES else (
            *_tag_problems(text), *(_document_problems(text, server_rendered)
                                    if path.suffix.lower() in {".html", ".htm"} else ()))
        for at, code in problems:
            counts[code] = counts.get(code, 0) + 1
            if counts[code] > _MAX_PER_CHECK:
                truncated = True
                continue
            line = text.count("\n", 0, at) + 1
            findings.append(_finding(code, rel, live_codes, line, text.splitlines()[line - 1].strip()))
    site = {p.relative_to(root).as_posix() for n in _SITE_FILES for p in root.rglob(n)
            if not _NOT_SHIPPED & set(p.relative_to(root).parts)}
    findings += _site_file_findings(site, live)
    order = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda f: (order.get(f.priority, 3), not f.seen_live, f.check_code, f.file, f.line))
    return CodeAudit(repo=repo, files_scanned=scanned, truncated=truncated, findings=findings,
                     patches=_patches(root, live, live_codes | set(counts)))


def _patches(root: Path, live: SeoAuditReport, found: set[str]) -> list[CodePatch]:
    wanted = [code for code in _SAFE_PATCHES if code in found]
    if not wanted:  # an empty list would mean every check
        return []
    result = run_fixes(SeoFixRequest(repo_path=str(root), base_url=live.website_url, apply=False,
                                     include_checks=wanted))
    # The header suggestions all carry the same full snippet, so equal diffs become one patch.
    patches: dict[str, CodePatch] = {}
    for a in result.actions:
        if a.diff and not _NOT_SHIPPED & set(Path(a.file_path).parts):
            key = a.diff if a.action == "suggested" else f"{a.file_path}\n{a.diff}"
            text = _HEADERS_NOTE if a.action == "suggested" else a.description
            patches[key] = CodePatch(file=a.file_path, description=text, diff=a.diff)
    return list(patches.values())[:_MAX_PATCHES]


if __name__ == "__main__":
    _live = SeoAuditReport.model_validate_json(sys.stdin.buffer.read())
    sys.stdout.write(scan(Path(sys.argv[1]), sys.argv[2], _live).model_dump_json())
