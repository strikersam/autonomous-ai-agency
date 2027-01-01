"""Findings grouped by the one change that clears them (services/audit_fix_groups.py)."""
from __future__ import annotations

import httpx
import pytest

from models.seo_audit import SeoAuditReport, SeoAuditRequest
from services.audit_fix_groups import _OTHER, fix_for, group_fixes
from services.seo_audit import SeoAuditEngine
from services.seo_checks import list_checks
from services.seo_code_audit import _EXTRA, CodeAudit, CodeFinding

TEXT = "<p>" + "word " * 300 + "</p>"
PAGES = {
    "/": "<html lang='en'><head><title>Home of the Acme company in Milan</title></head><body><h1>Acme</h1>"
         f"<a href='/app'>app</a><a href='/b'>b</a><img src='/x.png'>{TEXT}</body></html>",
    "/b": f"<html lang='en'><head><title>B</title></head><body><a href='/'>home</a>{TEXT}</body></html>",
    "/app": "<html lang='en'><head><title>App</title></head><body><div id='root'></div></body></html>",
}


async def _report() -> SeoAuditReport:
    def site(request: httpx.Request) -> httpx.Response:
        html = PAGES.get(request.url.path)
        return httpx.Response(200, html=html) if html else httpx.Response(404)

    return await SeoAuditEngine(transport=httpx.MockTransport(site)).run(
        SeoAuditRequest(website_url="https://acme.example/", max_pages=5), company_id="c", audit_id="a")


def _titles(groups) -> dict[str, set[str]]:
    return {g.title: {row.check_code for row, _ in g.rows} for g in groups}


def test_every_check_has_a_group():
    assert [c for c in [*(c.code for c in list_checks()), *_EXTRA] if fix_for(c) is _OTHER
            and c != "code_client_only_rendering"] == []


@pytest.mark.asyncio
async def test_one_server_setting_is_one_group():
    groups = group_fixes(await _report())
    headers = next(g for g in groups if g.title == "Add the security headers")
    assert len(headers.rows) >= 4 and headers.effort == 1
    assert [g.score for g in groups] == sorted((g.score for g in groups), reverse=True)


@pytest.mark.asyncio
async def test_a_blank_page_is_one_cause_and_nothing_is_lost():
    report = await _report()
    groups = group_fixes(report)
    by_title = {g.title: g for g in groups}
    blank = by_title["Make the page text visible without JavaScript"]
    assert {u for _, urls in blank.rows for u in urls} == {"https://acme.example/app"}
    # /b has text but no h1: that is the template's fault, not the blank page's.
    assert "h1_missing" in _titles(groups)["Correct the heading and page structure"]
    assert "h1_missing" in _titles(groups)[blank.title]
    pairs = [(row.check_code, u) for g in groups for row, urls in g.rows for u in urls]
    assert len(pairs) == len(set(pairs))
    assert {(c, p.url) for p in report.pages for c in p.issue_codes} <= set(pairs)
    assert {row.check_code for row in report.rows} == set().union(*_titles(groups).values())


@pytest.mark.asyncio
async def test_code_places_join_the_group_they_belong_to():
    def finding(check, live):
        return CodeFinding(check_code=check, name=check, priority="high", file="src/Img.jsx", line=4,
                           how_to_fix="x", seen_live=live)

    report = await _report()
    before = {g.title: g.findings for g in group_fixes(report)}
    after = {g.title: g for g in group_fixes(report, CodeAudit(repo="a/b", files_scanned=1, findings=[
        finding("image_missing_alt_attribute", True), finding("code_client_only_rendering", False)]))}
    images = after["Fix images in the shared image template"]
    assert images.code[0].line == 4 and images.findings == before[images.title]  # counted once
    blank = after["Make the page text visible without JavaScript"]
    assert blank.findings == before[blank.title] + 1
