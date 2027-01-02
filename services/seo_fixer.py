"""
services/seo_fixer.py - Repo-Aware SEO Auto-Fixer

When a company has a code repository available, this service remediates the
auto-fixable findings from a SEO audit directly in the repo checkout:

- HTML hygiene: meta charset, viewport, lang attribute (only when the request
  names the language), meta description,
  canonical link, Open Graph + Twitter card tags
- Image fixes: alt attributes (humanized from the filename), width/height
  size attributes (measured with Pillow when the image file exists locally)
- Link hygiene: rel="noopener" on target="_blank", protocol-relative -> https
- GEO files: robots.txt, sitemap.xml, llms.txt generation, written to the
  site's web root (``public/``, ``frontend/public/``...) when the repo has one
- AIO/AEO: JSON-LD for pages with none (WebPage, plus Organization and
  WebSite on the homepage when the site has no entity markup)
- Security headers: ready-to-apply config suggestions for the platform
  detected in the repo (netlify.toml / vercel.json / Wrangler), or a neutral
  list when there is none or more than one

All edits are *targeted text edits* (regex-scoped insertions and attribute
rewrites) rather than full DOM re-serialization, so diffs stay minimal and
the original formatting is preserved.

Default mode is a dry run that returns unified diffs; pass ``apply=True``
to write changes to disk. The caller is responsible for restricting
``repo_path`` to a safe workspace root (the API layer enforces this).
"""

from __future__ import annotations

import difflib
import html
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup

from models.seo_audit import SeoFixAction, SeoFixRequest, SeoFixResult
from services.seo_tags import StartTag, alt_from_src, iter_start_tags

log = logging.getLogger("seo_fixer")

# Directories never scanned for fixable files.
_SKIP_DIRS = {
    ".git", "node_modules", "dist", "build", "out", ".next", ".nuxt",
    "vendor", "__pycache__", ".venv", "venv", "coverage", ".cache",
}
_HTML_SUFFIXES = {".html", ".htm"}
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif"}

_HEAD_CLOSE_RE = re.compile(r"</head>", re.IGNORECASE)
# Hosting config files that show where the site is deployed.
_HOSTING_FILES = {
    "netlify": ("netlify.toml",),
    "vercel": ("vercel.json",),
    "cloudflare": ("wrangler.jsonc", "wrangler.json", "wrangler.toml"),
}
# Where static sites keep the files served at "/" (robots.txt, sitemap.xml...).
_WEB_ROOT_CANDIDATES = ("public", "frontend/public", "static", "site", "web/public")
_SITE_FILES = ("robots.txt", "sitemap.xml", "llms.txt")
_JSON_LD_RE = re.compile(r"application/ld\+json", re.IGNORECASE)
_ENTITY_TYPE_RE = re.compile(r'"@type"\s*:\s*"(?:Organization|WebSite)"', re.IGNORECASE)
_PROTOCOL_RELATIVE_RE = re.compile(r"(\b(?:src|href)\s*=\s*)([\"'])//", re.IGNORECASE)


def _humanize_filename(src: str) -> str:
    """Derive readable alt text from an image path: 'img/hero-banner_2.jpg' -> 'Hero banner 2'."""
    name = Path(src.split("?")[0]).stem
    words = re.sub(r"[-_]+", " ", name).strip()
    words = re.sub(r"\s+", " ", words)
    return words[:1].upper() + words[1:] if words else "Image"


def _unified_diff(before: str, after: str, rel_path: str) -> str:
    return "".join(difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{rel_path}",
        tofile=f"b/{rel_path}",
    ))


def _apply_edits(content: str, edits: List[Tuple[int, int, str]]) -> str:
    """Replace each ``(start, end, text)``; the edits are in order and do not overlap."""
    parts: List[str] = []
    pos = 0
    for start, end, text in edits:
        parts += [content[pos:start], text]
        pos = end
    return "".join(parts) + content[pos:]


class SeoFixer:
    """Applies (or proposes) automatic SEO remediations inside a repo checkout."""

    def __init__(self, request: SeoFixRequest) -> None:
        self.request = request
        self.repo = Path(request.repo_path).resolve()
        self.base_url = request.base_url.rstrip("/")
        self.actions: List[SeoFixAction] = []
        self._wanted = set(request.include_checks)
        self.web_root = self._detect_web_root()
        self._site_has_entity = False
        self._pages_without_lang: List[str] = []

    # ------------------------------------------------------------------
    # public entry point
    # ------------------------------------------------------------------

    def run(self) -> SeoFixResult:
        """Scan the repo, fix every enabled auto-fixable problem found."""
        if not self.repo.is_dir():
            return SeoFixResult(
                repo_path=str(self.repo), audit_id=self.request.audit_id,
                dry_run=not self.request.apply,
                summary=f"Repository path does not exist: {self.repo}",
            )

        html_files = self._find_html_files()
        self._site_has_entity = any(_ENTITY_TYPE_RE.search(
            f.read_text(encoding="utf-8", errors="replace")) for f in html_files)
        for path in html_files:
            try:
                self._fix_html_file(path)
            except Exception as exc:  # noqa: BLE001 - one bad file must not stop the run
                log.warning("SEO fixer skipped %s: %s", path, exc)

        self._fix_site_files(html_files)
        self._suggest_lang()
        self._suggest_security_headers()

        modified = sum(1 for a in self.actions if a.action == "modified")
        created = sum(1 for a in self.actions if a.action == "created")
        suggested = sum(1 for a in self.actions if a.action == "suggested")
        mode = "applied" if self.request.apply else "proposed (dry run)"
        return SeoFixResult(
            repo_path=str(self.repo),
            audit_id=self.request.audit_id,
            dry_run=not self.request.apply,
            files_scanned=len(html_files),
            files_modified=modified,
            files_created=created,
            suggestions=suggested,
            actions=self.actions,
            summary=(
                f"Scanned {len(html_files)} HTML file(s); {mode} "
                f"{modified} modification(s), {created} new file(s), "
                f"{suggested} suggestion(s)."
            ),
        )

    # ------------------------------------------------------------------
    # discovery
    # ------------------------------------------------------------------

    def _enabled(self, check_code: str) -> bool:
        return not self._wanted or check_code in self._wanted

    def _detect_web_root(self) -> Path:
        """The directory served at "/": the repo root unless a known static
        directory already holds a site file (robots.txt, sitemap.xml, llms.txt).

        Writing robots.txt to the repo root of a Vite or Next app does nothing:
        only ``public/`` is served, so the fix has to land there.
        """
        if any((self.repo / name).is_file() for name in _SITE_FILES):
            return self.repo
        dirs = [self.repo / rel for rel in _WEB_ROOT_CANDIDATES if (self.repo / rel).is_dir()]
        for candidate in dirs:
            if any((candidate / n).is_file() for n in _SITE_FILES):
                return candidate
        # A fresh JS app (Vite, Next...) serves public/ next to its package.json
        # even before it holds any site file.
        for candidate in dirs:
            if (candidate.parent / "package.json").is_file() or (candidate / "index.html").is_file():
                return candidate
        return self.repo

    def _find_html_files(self) -> List[Path]:
        files: List[Path] = []
        # os.walk with in-place dirnames pruning so we never descend into
        # .git/node_modules/dist on large repos (rglob would walk them first).
        for dirpath, dirnames, filenames in os.walk(self.repo):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for filename in filenames:
                path = Path(dirpath) / filename
                if path.suffix.lower() in _HTML_SUFFIXES:
                    files.append(path)
        files.sort()
        return files

    def _record(
        self,
        check_code: str,
        path: Path,
        action: str,
        description: str,
        diff: str,
        new_content: Optional[str] = None,
    ) -> None:
        rel = str(path.relative_to(self.repo)) if path.is_absolute() else str(path)
        applied = False
        if self.request.apply and action in ("modified", "created") and new_content is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(new_content, encoding="utf-8")
            applied = True
        self.actions.append(SeoFixAction(
            check_code=check_code, file_path=rel,
            action=action,  # type: ignore[arg-type]
            description=description, diff=diff, applied=applied,
        ))

    # ------------------------------------------------------------------
    # per-file HTML fixes
    # ------------------------------------------------------------------

    def _fix_html_file(self, path: Path) -> None:
        original = path.read_text(encoding="utf-8", errors="replace")
        content = original
        rel = str(path.relative_to(self.repo))
        soup = BeautifulSoup(original, "lxml")
        descriptions: List[str] = []
        fired: List[str] = []

        head_open = next(iter_start_tags(content, "head"), None)
        head_close = _HEAD_CLOSE_RE.search(content)
        title = (soup.title.get_text().strip() if soup.title else "") or _humanize_filename(rel)

        def insert_in_head(snippet: str, at_start: bool = False) -> bool:
            nonlocal content
            m_open = next(iter_start_tags(content, "head"), None)
            m_close = _HEAD_CLOSE_RE.search(content)
            if at_start and m_open:
                pos = m_open.end
            elif m_close:
                pos = m_close.start()
            else:
                return False
            content = content[:pos] + snippet + content[pos:]
            return True

        has_head = bool(head_open and head_close)

        # charset
        if (self._enabled("validation_missing_charset") and has_head
                and not soup.find("meta", charset=True)
                and not soup.find("meta", attrs={"http-equiv": re.compile("^content-type$", re.I)})):
            if insert_in_head('\n    <meta charset="utf-8">', at_start=True):
                fired.append("validation_missing_charset")
                descriptions.append("added <meta charset>")

        # viewport
        if (self._enabled("validation_missing_viewport") and has_head
                and not soup.find("meta", attrs={"name": re.compile("^viewport$", re.I)})):
            if insert_in_head('\n    <meta name="viewport" content="width=device-width, initial-scale=1">'):
                fired.append("validation_missing_viewport")
                descriptions.append("added viewport meta tag")

        # lang attribute
        if self._enabled("validation_missing_lang"):
            content, added = self._add_lang(content, rel)
            if added:
                fired.append("validation_missing_lang")
                descriptions.append(f'added lang="{self.request.default_lang}"')

        # meta description derived from the first substantial paragraph
        description_text = ""
        if (self._enabled("meta_desc_missing") and has_head
                and not soup.find("meta", attrs={"name": re.compile("^description$", re.I)})):
            description_text = self._derive_description(soup)
            if description_text:
                escaped = description_text.replace('"', "&quot;")
                if insert_in_head(f'\n    <meta name="description" content="{escaped}">'):
                    fired.append("meta_desc_missing")
                    descriptions.append("added meta description derived from page copy")

        # canonical (requires base_url to build an absolute URL)
        if (self._enabled("canonical_missing") and has_head and self.base_url
                and not soup.find("link", rel=lambda v: v and "canonical" in v)):
            canonical_url = self._canonical_url_for(self._url_rel(path))
            if insert_in_head(f'\n    <link rel="canonical" href="{canonical_url}">'):
                fired.append("canonical_missing")
                descriptions.append(f"added canonical link {canonical_url}")

        # Open Graph
        if (self._enabled("social_missing_open_graph") and has_head
                and not soup.find("meta", property=re.compile("^og:", re.I))):
            og_desc = description_text or self._derive_description(soup)
            snippet = (
                f'\n    <meta property="og:type" content="website">'
                f'\n    <meta property="og:title" content="{title.replace(chr(34), "&quot;")}">'
            )
            if og_desc:
                snippet += f'\n    <meta property="og:description" content="{og_desc.replace(chr(34), "&quot;")}">'
            if self.base_url:
                snippet += f'\n    <meta property="og:url" content="{self._canonical_url_for(self._url_rel(path))}">'
            if insert_in_head(snippet):
                fired.append("social_missing_open_graph")
                descriptions.append("added Open Graph tags")

        # Twitter card
        if (self._enabled("social_missing_twitter_card") and has_head
                and not soup.find("meta", attrs={"name": re.compile("^twitter:card$", re.I)})):
            if insert_in_head('\n    <meta name="twitter:card" content="summary_large_image">'):
                fired.append("social_missing_twitter_card")
                descriptions.append("added twitter:card meta tag")

        # JSON-LD for AI Overviews / answer engines
        snippet, code = self._structured_data_snippet(original, path, rel, title, description_text)
        if snippet and has_head and insert_in_head(snippet):
            fired.append(code)
            descriptions.append("added JSON-LD structured data")

        # rel="noopener" on target="_blank"
        if self._enabled("security_unsafe_cross_origin_links"):
            content, count = self._add_noopener(content)
            if count:
                fired.append("security_unsafe_cross_origin_links")
                descriptions.append(f'added rel="noopener" to {count} target="_blank" link(s)')

        # protocol-relative resources -> https
        if self._enabled("security_protocol_relative_resources"):
            content, count = _PROTOCOL_RELATIVE_RE.subn(r"\1\2https://", content)
            if count:
                fired.append("security_protocol_relative_resources")
                descriptions.append(f"rewrote {count} protocol-relative URL(s) to https")

        # image alt + size + lazy-loading attributes
        if (self._enabled("image_missing_alt_attribute")
                or self._enabled("image_missing_size_attributes")
                or self._enabled("image_not_lazy_loaded")):
            content, alt_count, size_count, lazy_count = self._fix_images(content, path)
            if alt_count:
                fired.append("image_missing_alt_attribute")
                descriptions.append(f"added alt text to {alt_count} image(s)")
            if size_count:
                fired.append("image_missing_size_attributes")
                descriptions.append(f"added width/height to {size_count} image(s)")
            if lazy_count:
                fired.append("image_not_lazy_loaded")
                descriptions.append(f'added loading="lazy" to {lazy_count} below-the-fold image(s)')

        if content != original:
            diff = _unified_diff(original, content, rel)
            self._record(
                fired[0] if len(fired) == 1 else "multiple",
                path, "modified", "; ".join(descriptions), diff, new_content=content,
            )

    def _is_homepage(self, path: Path) -> bool:
        return path.parent == self.web_root and path.name.lower() in ("index.html", "home.html")

    def _structured_data_snippet(self, html: str, path: Path, rel: str, title: str,
                                 description: str) -> Tuple[str, str]:
        """A JSON-LD block for a page that has none, with the check it fixes.

        Pages that already carry JSON-LD are left alone: rewriting hand-written
        structured data is a judgement call, not a mechanical fix.
        """
        if _JSON_LD_RE.search(html):
            return "", ""
        add_entity = (self._enabled("aio_missing_organization_schema")
                      and not self._site_has_entity and self._is_homepage(path))
        if not (self._enabled("aio_no_structured_data") or add_entity):
            return "", ""
        url = self._canonical_url_for(self._url_rel(path)) if self.base_url else ""
        page: Dict[str, str] = {"@type": "WebPage", "name": title}
        if url:
            page["url"] = url
        if description:
            page["description"] = description
        graph: List[Dict[str, str]] = [page]
        if add_entity:
            name = self.request.site_name or title
            graph.append({"@type": "Organization", "name": name, **({"url": self.base_url} if self.base_url else {})})
            graph.append({"@type": "WebSite", "name": name, **({"url": self.base_url} if self.base_url else {})})
            self._site_has_entity = True
        body = json.dumps({"@context": "https://schema.org", "@graph": graph}, indent=2)
        body = body.replace("</", "<\\/")  # never close the script tag from inside the data
        code = "aio_missing_organization_schema" if add_entity else "aio_no_structured_data"
        return f'\n    <script type="application/ld+json">\n{body}\n    </script>', code

    def _derive_description(self, soup: BeautifulSoup) -> str:
        for p in soup.find_all("p"):
            text = " ".join(p.get_text(" ").split())
            if len(text) >= 50:
                if len(text) > 155:
                    text = text[:152].rsplit(" ", 1)[0] + "..."
                return text
        return ""

    def _url_rel(self, path: Path) -> str:
        """*path* as served: relative to the web root when it lives there."""
        try:
            return str(path.relative_to(self.web_root)).replace("\\", "/")
        except ValueError:
            return str(path.relative_to(self.repo)).replace("\\", "/")

    def _served(self, html_files: List[Path]) -> List[Path]:
        """Pages the site serves: all of them, or only the web root's."""
        if self.web_root == self.repo:
            return html_files
        return [f for f in html_files if self.web_root in f.parents]

    def _canonical_url_for(self, rel_path: str) -> str:
        slug = rel_path.replace("\\", "/")
        if slug.endswith("index.html"):
            slug = slug[: -len("index.html")]
        return f"{self.base_url}/{slug}".rstrip("/") or self.base_url

    def _add_lang(self, content: str, rel: str) -> Tuple[str, bool]:
        """Declare the requested language; without one, note the page for a suggestion."""
        tag = next(iter_start_tags(content, "html"), None)
        if tag is None or tag.opaque or tag.mentions("lang"):
            return content, False
        if not self.request.default_lang:
            self._pages_without_lang.append(rel)
            return content, False
        pos = tag.start + len("<html")
        lang = html.escape(self.request.default_lang)
        return f'{content[:pos]} lang="{lang}"{content[pos:]}', True

    def _suggest_lang(self) -> None:
        """Ask for the language instead of guessing it: a wrong one is worse than none."""
        for rel in self._pages_without_lang:
            self._record(
                "validation_missing_lang", Path(rel), "suggested",
                "The <html> tag declares no language. Set default_lang in the fix "
                "request to the language of the page text to add it.", "",
            )

    @staticmethod
    def _add_noopener(content: str) -> Tuple[str, int]:
        edits: List[Tuple[int, int, str]] = []
        for tag in iter_start_tags(content, "a"):
            target, rel = tag.get("target"), tag.get("rel")
            if target is None or (target.value or "").lower() != "_blank" or tag.opaque:
                continue
            if rel is None:
                if not tag.mentions("rel", include_data=False):
                    edits.append((tag.insert_at, tag.insert_at, ' rel="noopener"'))
                continue
            value = rel.value or ""
            if rel.templated or re.search(r"\bnoopener\b|\bnoreferrer\b", value, re.IGNORECASE):
                continue
            quote = rel.quote or '"'
            if not rel.quote:
                value = value.replace('"', "&quot;")
            edits.append((rel.start, rel.end, f"rel={quote}{f'{value} noopener'.strip()}{quote}"))
        return _apply_edits(content, edits), len(edits)

    def _fix_images(self, content: str, html_path: Path) -> Tuple[str, int, int, int]:
        counts = {"alt": 0, "size": 0, "lazy": 0}
        edits: List[Tuple[int, int, str]] = []
        for index, tag in enumerate(iter_start_tags(content, "img")):
            additions = self._image_additions(tag, html_path, first=index == 0)
            for kind in additions:
                counts[kind] += 1
            if additions:
                edits.append((tag.insert_at, tag.insert_at, "".join(additions.values())))
        return _apply_edits(content, edits), counts["alt"], counts["size"], counts["lazy"]

    def _image_additions(self, tag: StartTag, html_path: Path, first: bool) -> Dict[str, str]:
        """The attributes to add to one <img>, by kind (alt, size, lazy)."""
        additions: Dict[str, str] = {}
        if tag.opaque:
            return additions
        # With a lazy-loading script, data-src is the image and src a placeholder.
        source = tag.get("data-src") or tag.get("src")
        src = "" if source is None or source.templated else (source.value or "")
        if self._enabled("image_missing_alt_attribute") and not tag.mentions("alt"):
            alt = alt_from_src(src)
            if alt:
                additions["alt"] = f' alt="{html.escape(alt)}"'
        if (self._enabled("image_missing_size_attributes") and src
                and not src.startswith(("http:", "https:", "//", "data:"))
                and not tag.mentions("width") and not tag.mentions("height")):
            dims = self._measure_image(html_path, src)
            if dims:
                additions["size"] = f' width="{dims[0]}" height="{dims[1]}"'
        # The first image is treated as the LCP/hero candidate and kept eager.
        if self._enabled("image_not_lazy_loaded") and not first and not tag.mentions("loading"):
            additions["lazy"] = ' loading="lazy"'
        return additions

    def _measure_image(self, html_path: Path, src: str) -> Optional[Tuple[int, int]]:
        raw_src = src.split("?")[0]
        # Site-absolute srcs ("/img/x.png") are rooted at the repo; relative
        # srcs resolve against the page's own directory.
        if raw_src.startswith("/"):
            candidate = (self.repo / raw_src.lstrip("/")).resolve()
        else:
            candidate = (html_path.parent / raw_src).resolve()
        # Path-aware containment check (str.startswith would accept sibling
        # directories like /repo-copy when the repo is /repo).
        try:
            candidate.relative_to(self.repo)
        except ValueError:
            return None
        if candidate.suffix.lower() not in _IMAGE_SUFFIXES or not candidate.is_file():
            return None
        try:
            from PIL import Image

            with Image.open(candidate) as img:
                return int(img.width), int(img.height)
        except Exception as exc:  # noqa: BLE001 - measurement is best-effort
            log.warning("Could not measure image %s (from %s): %s",
                        candidate, html_path, exc)
            return None

    # ------------------------------------------------------------------
    # site-level file generation (GEO)
    # ------------------------------------------------------------------

    def _fix_site_files(self, html_files: List[Path]) -> None:
        site_name = self.request.site_name or (self.base_url or str(self.repo.name))

        # robots.txt
        robots_path = self.web_root / "robots.txt"
        if self._enabled("geo_missing_robots_txt") and not robots_path.exists():
            sitemap_line = f"Sitemap: {self.base_url}/sitemap.xml\n" if self.base_url else ""
            body = "User-agent: *\nAllow: /\n\n" + sitemap_line
            self._record("geo_missing_robots_txt", robots_path, "created",
                         "generated robots.txt allowing all crawlers and declaring the sitemap",
                         body, new_content=body)
        elif self._enabled("geo_sitemap_not_in_robots") and robots_path.exists() and self.base_url:
            existing = robots_path.read_text(encoding="utf-8", errors="replace")
            if "sitemap:" not in existing.lower():
                updated = existing.rstrip("\n") + f"\n\nSitemap: {self.base_url}/sitemap.xml\n"
                self._record("geo_sitemap_not_in_robots", robots_path, "modified",
                             "declared sitemap.xml in robots.txt",
                             _unified_diff(existing, updated, "robots.txt"),
                             new_content=updated)

        # sitemap.xml from the repo's HTML pages
        sitemap_path = self.web_root / "sitemap.xml"
        if (self._enabled("geo_missing_sitemap") and not sitemap_path.exists()
                and self.base_url and html_files):
            today = datetime.now(timezone.utc).date().isoformat()
            urls = []
            for f in self._served(html_files):
                rel = self._url_rel(f)
                if rel.endswith("index.html"):
                    rel = rel[: -len("index.html")]
                loc = f"{self.base_url}/{rel}".rstrip("/") or self.base_url
                urls.append(
                    f"  <url>\n    <loc>{loc}</loc>\n    <lastmod>{today}</lastmod>\n  </url>"
                )
            body = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                + "\n".join(urls) + "\n</urlset>\n"
            )
            self._record("geo_missing_sitemap", sitemap_path, "created",
                         f"generated sitemap.xml with {len(urls)} URL(s)", body,
                         new_content=body)

        # llms.txt (GEO discoverability for AI agents)
        llms_path = self.web_root / "llms.txt"
        if self._enabled("geo_missing_llms_txt") and not llms_path.exists():
            links = []
            for f in self._served(html_files)[:20]:
                rel = self._url_rel(f)
                label = _humanize_filename(rel)
                loc = f"{self.base_url}/{rel}" if self.base_url else f"/{rel}"
                links.append(f"- [{label}]({loc})")
            body = (
                f"# {site_name}\n\n"
                "> Concise, AI-readable map of this site's most important content.\n\n"
                "## Pages\n\n" + "\n".join(links) + "\n"
            )
            self._record("geo_missing_llms_txt", llms_path, "created",
                         "generated llms.txt content map for AI crawlers", body,
                         new_content=body)

    # ------------------------------------------------------------------
    # security header suggestions (platform-aware)
    # ------------------------------------------------------------------

    _SECURITY_HEADERS: Dict[str, str] = {
        "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
        "Content-Security-Policy": "default-src 'self'; img-src 'self' data: https:; "
                                   "script-src 'self'; style-src 'self' 'unsafe-inline'",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "SAMEORIGIN",
        "Referrer-Policy": "strict-origin-when-cross-origin",
    }

    def _suggest_security_headers(self) -> None:
        header_checks = {
            "Strict-Transport-Security": "security_missing_hsts",
            "Content-Security-Policy": "security_missing_csp",
            "X-Content-Type-Options": "security_missing_x_content_type_options",
            "X-Frame-Options": "security_missing_x_frame_options",
            "Referrer-Policy": "security_missing_referrer_policy",
        }
        enabled = [(header, code) for header, code in header_checks.items()
                   if self._enabled(code)]
        if not enabled:
            return

        target, snippet, scope = self._header_config()

        # One suggestion per enabled check so SeoFixAction.check_code stays
        # accurate for include_checks filtering and downstream consumers.
        for header, code in enabled:
            self._record(
                code, Path(target), "suggested",
                f"Set the {header} header on all responses (snippet covers the "
                f"full recommended set for {scope}). "
                "Review the CSP policy against the site's actual resource "
                "origins before applying.",
                snippet,
            )

    def _header_config(self) -> Tuple[str, str, str]:
        """Target file, snippet and a description of what the snippet is for."""
        found = {platform: [n for n in names if (self.repo / n).is_file()]
                 for platform, names in _HOSTING_FILES.items()}
        platforms = [platform for platform, names in found.items() if names]
        neutral = "security-headers (server config)"
        if len(platforms) > 1:
            files = ", ".join(name for names in found.values() for name in names)
            plain = "".join(f"{k}: {v}\n" for k, v in self._SECURITY_HEADERS.items())
            return neutral, plain, (
                f"any host; the repo has config for several ({files}), so add it to the "
                "one that serves the site")
        detected = "the detected hosting platform"
        if platforms == ["netlify"]:
            return "netlify.toml", self._netlify_headers_snippet(), detected
        if platforms == ["vercel"]:
            return "vercel.json", self._vercel_headers_snippet(), detected
        target = "_headers" if platforms else neutral
        return target, self._headers_file_snippet(), detected

    def _netlify_headers_snippet(self) -> str:
        lines = ['[[headers]]', '  for = "/*"', "  [headers.values]"]
        for k, v in self._SECURITY_HEADERS.items():
            lines.append(f'    {k} = "{v}"')
        return "\n".join(lines) + "\n"

    def _vercel_headers_snippet(self) -> str:
        import json as _json

        return _json.dumps({
            "headers": [{
                "source": "/(.*)",
                "headers": [{"key": k, "value": v} for k, v in self._SECURITY_HEADERS.items()],
            }]
        }, indent=2) + "\n"

    def _headers_file_snippet(self) -> str:
        lines = ["/*"]
        for k, v in self._SECURITY_HEADERS.items():
            lines.append(f"  {k}: {v}")
        return "\n".join(lines) + "\n"


def run_fixes(request: SeoFixRequest) -> SeoFixResult:
    """Convenience wrapper used by the API layer and skill executor."""
    return SeoFixer(request).run()
