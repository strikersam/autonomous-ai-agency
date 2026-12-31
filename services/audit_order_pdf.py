"""services/audit_order_pdf.py — the PDF a buyer gets.

Shorter than the internal report (:mod:`services.seo_report_pdf`): what to fix, why, and on
which pages or source lines, most urgent first. No revenue model and no scoring internals.
"""
from __future__ import annotations

import textwrap
from io import BytesIO

from reportlab.lib.pagesizes import A4
from reportlab.lib.units import inch
from reportlab.platypus import KeepTogether, PageBreak, Paragraph, Preformatted, SimpleDocTemplate, Spacer, Table

from models.seo_audit import SeoAuditReport, SeoIssueReportRow
from services.seo_code_audit import CodeAudit, CodeFinding
from services.seo_report_pdf import _META_TABLE_STYLE, _TABLE_STYLE, _cell, _esc, _styles

_TEST_NOTICE = "TEST ORDER: no real payment was taken. This is not an invoice."
_AREAS = {"technical": "Search engines can read and index the site", "content": "Text content",
          "aio": "Answers in AI assistants (structured data)", "geo": "Visibility to AI crawlers",
          "social": "Previews when shared", "security": "Security headers and links"}
_PRIORITY = {"high": 0, "medium": 1, "low": 2}
_MAX_ROWS = 80
_MAX_DIFF_LINES = 30


def render_order_pdf(report: SeoAuditReport, code: CodeAudit | None, business_name: str,
                     note: str = "") -> bytes:
    """Render the delivered report."""
    styles = _styles()
    sections = [_summary(report, code, business_name, note, styles), _fixes(report, styles)]
    if code:
        sections.append(_code_findings(code, styles))
        if code.patches:
            sections.append(_patches(code, styles))
    flow: list = []
    for section in sections:
        flow += [*([PageBreak()] if flow else []), *section]
    out = BytesIO()
    SimpleDocTemplate(out, pagesize=A4, title=f"Website audit: {report.website_url}",
                      leftMargin=0.7 * inch, rightMargin=0.7 * inch).build(
        flow, onFirstPage=_footer, onLaterPages=_footer)
    return out.getvalue()


def _footer(canvas, doc) -> None:
    canvas.saveState()
    canvas.setFont("Helvetica", 7)
    canvas.drawString(0.7 * inch, 0.45 * inch, f"{_TEST_NOTICE}  Page {doc.page}")
    canvas.restoreState()


def _text(text: str, styles, style: str = "Body") -> Paragraph:
    return Paragraph(_esc(text), styles[style])


def _table(rows: list[list], widths: list[float], styles) -> Table:
    data = [[_cell(c, styles, bold=i == 0) for c in row] for i, row in enumerate(rows)]
    table = Table(data, colWidths=[w * inch for w in widths], repeatRows=1)
    table.setStyle(_TABLE_STYLE)
    return table


def _rows(report: SeoAuditReport) -> list[SeoIssueReportRow]:
    return sorted(report.rows, key=lambda r: (_PRIORITY.get(r.issue_priority, 3), -r.urls_affected))


def _summary(report: SeoAuditReport, code: CodeAudit | None, business_name: str, note: str, styles) -> list:
    counts = {p: sum(r.issue_priority == p for r in report.rows) for p in _PRIORITY}
    facts = [("Website", report.website_url), ("Date", str(report.completed_at or "")[:10]),
             ("Pages read", str(report.pages_crawled)), ("Overall score", f"{report.health_score:.0f} out of 100"),
             ("Problems found", ", ".join(f"{n} {p} priority" for p, n in counts.items()))]
    if code:
        facts.append(("Source code", f"{code.repo}: {len(code.findings)} places to change"))
    table = Table([[_text(k, styles, "CoverMeta"), _text(v, styles, "CoverMeta")] for k, v in facts],
                  colWidths=[1.6 * inch, 5.2 * inch])
    table.setStyle(_META_TABLE_STYLE)
    top = [r for r in _rows(report) if r.issue_priority == "high"][:5] or _rows(report)[:3]
    return [
        _text("Website Audit", styles, "CoverTitle"),
        _text(f"Prepared for {business_name}", styles, "CoverSub"),
        _text(_TEST_NOTICE, styles, "CoverSub"), Spacer(1, 10), table, Spacer(1, 6),
        *([_text(note, styles)] if note else []),
        *([_text("Start here", styles, "H2")] if top else []),
        *(_text(f"{i}. {r.issue_name}: {r.how_to_fix}", styles) for i, r in enumerate(top, 1)),
        _text("Scores by area", styles, "H2"),
        _table([["Area", "Score out of 100"], *([_AREAS.get(k, k), f"{v:.0f}"] for k, v in
                                               sorted(report.pillar_scores.items(), key=lambda kv: kv[1]))],
               [5.0, 1.8], styles),
    ]


def _fixes(report: SeoAuditReport, styles) -> list:
    flow: list = [_text("What to fix, and where", styles, "H1")]
    if not report.rows:
        return [*flow, _text("No problems were found on the pages read.", styles)]
    for row in _rows(report):
        more = row.urls_affected - len(row.sample_urls)
        flow.append(KeepTogether([
            _text(f"{row.issue_name} ({row.issue_priority} priority)", styles, "H3"),
            _text(row.description, styles),
            Paragraph(f"<b>Fix:</b> {_esc(row.how_to_fix)}", styles["Body"]),
            *(_text(url, styles, "BodySmall") for url in row.sample_urls),
            *([_text(f"and {more} more", styles, "BodySmall")] if row.sample_urls and more > 0 else []),
        ]))
    return flow


def _code_findings(code: CodeAudit, styles) -> list:
    live = sum(f.seen_live for f in code.findings)
    flow: list = [_text("In your source code", styles, "H1"), _text(
        f"Read {code.files_scanned} source files of {code.repo}. Places to change: {len(code.findings)}, "
        f"of which {live} match a problem on the live site."
        + (" The list is cut to the first results of each check." if code.truncated else ""), styles)]
    if not code.findings:
        return flow
    flow += [_findings_table(code.findings[:_MAX_ROWS], styles), _text("How to fix them", styles, "H2")]
    for name, fix in {f.name: f.how_to_fix for f in code.findings}.items():
        flow.append(Paragraph(f"<b>{_esc(name)}.</b> {_esc(fix)}", styles["Body"]))
    return flow


def _findings_table(findings: list[CodeFinding], styles) -> Table:
    return _table([["Priority", "Problem", "Where in the code", "Also on the live site"], *(
        [f.priority.capitalize(), f.name, f"{f.file}:{f.line}" if f.line else f.file, "Yes" if f.seen_live else "No"]
        for f in findings)], [0.7, 2.4, 2.8, 0.9], styles)


def _patches(code: CodeAudit, styles) -> list:
    flow: list = [_text("Proposed code changes", styles, "H1"),
                  _text("Suggestions for your developer to review and test. Nothing was changed in your "
                        "repository.", styles)]
    for patch in code.patches:
        lines = patch.diff.splitlines()
        if len(lines) > _MAX_DIFF_LINES:
            lines = [*lines[:_MAX_DIFF_LINES], f"... {len(lines) - _MAX_DIFF_LINES} more lines"]
        wrapped = [part for line in lines for part in textwrap.wrap(
            line, 105, subsequent_indent="        ", replace_whitespace=False,
            drop_whitespace=False, break_on_hyphens=False) or [""]]
        code_style = styles["Code"].clone("Diff", fontSize=6.5, leading=8, leftIndent=0)
        flow += [_text(patch.file, styles, "H2"), _text(patch.description, styles),
                 Preformatted("\n".join(wrapped), code_style), Spacer(1, 8)]
    return flow
