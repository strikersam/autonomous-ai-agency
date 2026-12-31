"""services/audit_fix_groups.py — findings that one change fixes, best return first.

An audit lists findings per check, but a buyer fixes causes: five missing headers are one
server setting, and a page that is blank without JavaScript fails six checks at once. Every
check belongs to exactly one group. A group's rank is what it clears (findings weighted by
priority) divided by its effort. That is a return on work, not a promise of revenue.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from models.seo_audit import SeoAuditReport, SeoIssueReportRow
from services.seo_code_audit import CodeAudit, CodeFinding

EMPTY_PAGE_WORDS = 20
EFFORT = {1: "small", 2: "medium", 3: "large"}
_WEIGHT = {"high": 10, "medium": 4, "low": 1}
# Checks that fail only because a page has no text, whatever its author wrote.
_EMPTY_PAGE_CODES = {"h1_missing", "h2_missing", "content_low_word_count", "links_no_internal_outlinks",
                     "geo_no_semantic_landmarks", "aio_no_structured_data", "aio_missing_breadcrumb_schema",
                     "code_client_only_rendering"}


@dataclass(frozen=True)
class _Fix:
    title: str
    action: str
    effort: int
    codes: tuple[str, ...]  # check codes or prefixes; the first group that matches wins


_RENDER = _Fix(
    "Make the page text visible without JavaScript",
    "Render or pre-render the page on the server, so its text, headings and links are in the HTML. If the "
    "page is an app behind a login, keep it out of search instead and skip this group.", 3, ())
_FIXES = (
    _Fix("Let the right pages into search results",
         "Correct the index and canonical settings, usually one template or hosting setting.", 1,
         ("directive_", "canonical_canonicalised", "canonical_multiple", "canonical_relative")),
    _Fix("Add the security headers", "Set all of them in one place, the web server or hosting settings: X-Content-Type-Options: nosniff, "
         "X-Frame-Options: SAMEORIGIN, Referrer-Policy: strict-origin-when-cross-origin, "
         "Strict-Transport-Security: max-age=31536000. Start the content policy with "
         "Content-Security-Policy-Report-Only, because an incomplete policy blocks analytics, fonts and "
         "booking widgets.", 1,
         ("security_missing_",)),
    _Fix("Correct unsafe links and resources",
         "Search and replace in the shared templates: https addresses, and rel=\"noopener\" on links that open "
         "a new tab.", 1, ("security_", "links_localhost_or_dev")),
    _Fix("Complete the shared page header",
         "Add the missing tags to the one template that every page's <head> comes from.", 1,
         ("canonical_missing", "social_", "validation_", "hreflang_", "geo_missing_rss_feed")),
    _Fix("Publish the files that crawlers look for",
         "Add or correct robots.txt, sitemap.xml and llms.txt at the root of the site.", 1,
         ("geo_missing_robots", "geo_missing_sitemap", "geo_sitemap", "geo_missing_llms", "geo_ai_crawlers",
          "response_blocked", "code_file_not_served")),
    _Fix("Fix images in the shared image template",
         "Set alt text, width, height, lazy loading and compression where images are output.", 2, ("image_",)),
    _Fix("Correct the heading and page structure",
         "Adjust the page templates: one <h1>, ordered headings and semantic landmarks.", 2,
         ("h1_", "h2_", "geo_")),
    _Fix("Add structured data to the templates",
         "Generate the JSON-LD from the page templates, so every page of a type gets it.", 2, ("aio_",)),
    _Fix("Repair links and redirects",
         "Update the shared menu and footer first; links there repeat on every page.", 2,
         ("links_", "response_", "pagination_")),
    _Fix("Rewrite titles and descriptions",
         "Write a unique title and description per page; start with the pages that bring customers.", 2,
         ("title_", "meta_desc_")),
    _Fix("Speed up the server", "Add caching in front of the slow pages.", 2, ("performance_",)),
    _Fix("Improve the text", "Extend or rewrite the pages listed.", 3, ("content_",)),
    _Fix("Clean up page addresses",
         "Change the address pattern once, with permanent redirects from the old addresses.", 3, ("url_",)),
)
_OTHER = _Fix("Other findings", "Follow the advice under each finding.", 2, ())


@dataclass
class FixGroup:
    """One piece of work and everything it clears."""

    title: str
    action: str
    effort: int
    rows: list[tuple[SeoIssueReportRow, list[str]]] = field(default_factory=list)  # with the pages
    code: list[CodeFinding] = field(default_factory=list)
    value: int = 0
    findings: int = 0

    @property
    def pages(self) -> int:
        """Different pages it improves."""
        return len({url for _, urls in self.rows for url in urls})

    @property
    def score(self) -> float:
        """What it clears per unit of effort."""
        return self.value / self.effort

    def _count(self, priority: str, times: int) -> None:
        self.value += _WEIGHT.get(priority, 1) * times
        self.findings += times


def fix_for(code: str) -> _Fix:
    """The group a check belongs to."""
    return next((fix for fix in _FIXES if code.startswith(fix.codes)), _OTHER)


def _split(code: str, urls: Iterable[str], empty: set[str]) -> list[tuple[_Fix, list[str]]]:
    """A check's pages by cause: blank pages fail for one reason, the others for the check's own."""
    urls = list(urls)
    blank = [u for u in urls if u in empty] if code in _EMPTY_PAGE_CODES else []
    rest = [u for u in urls if u not in blank]
    parts = [(_RENDER, blank)] if blank else []
    return [*parts, (fix_for(code), rest)] if rest or not blank else parts


def group_fixes(report: SeoAuditReport, code: CodeAudit | None = None) -> list[FixGroup]:
    """Every finding once, grouped by the change that clears it, best return first."""
    groups: dict[str, FixGroup] = {}

    def group(fix: _Fix) -> FixGroup:
        return groups.setdefault(fix.title, FixGroup(fix.title, fix.action, fix.effort))

    empty = {p.url for p in report.pages
             if p.status_code == 200 and "html" in p.content_type and p.word_count < EMPTY_PAGE_WORDS}
    pages: dict[str, list[str]] = {}
    for page in report.pages:
        for check in page.issue_codes:
            pages.setdefault(check, []).append(page.url)
    for row in report.rows:
        for fix, urls in _split(row.check_code, pages.get(row.check_code, row.sample_urls), empty):
            target = group(fix)
            target.rows.append((row, urls))
            target._count(row.issue_priority, max(len(urls), 1))
    for finding in code.findings if code else ():
        target = group(_RENDER if finding.check_code in _EMPTY_PAGE_CODES else fix_for(finding.check_code))
        target.code.append(finding)
        if not finding.seen_live:  # a live one is already counted on its pages
            target._count(finding.priority, 1)
    return sorted(groups.values(), key=lambda g: (-g.score, g.effort, g.title))
