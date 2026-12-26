# Plan: Determine whether any SEO/GEO/AEO/AIO findings for Autonomous AI Agency are still open in this repo and, if so, fix them in the served web root plus changelog, otherwise report no-change.

Written by the agent on 2026-12-26; the PR is reviewed against it.

## Files that change
- (none named)

## Order of work
1. Read-only baseline: POST https://autonomous-ai-agency.strikersam.workers.dev/api/company/6a3cea2bd007e7483713fe65/seo/audit then GET /api/company/6a3cea2bd007e7483713fe65/seo/audits to diff against the previous audit. Independently confirm the on-disk state of PR #2269's work: locate the served web root (expected frontend/public/) and check for robots.txt, sitemap.xml, llms.txt, and any JSON-LD/FAQ markup; also read services/seo_fixer.py to confirm SeoFixResult validates and that the fixer actually writes those three files. Do not edit anything in this step. Done when: A written list of findings marked NEW / STILL-OPEN / ALREADY-FIXED, with the current audit scores, and a yes/no per GEO file and JSON-LD type (Organization, WebSite, WebPage, BreadcrumbList, FAQPage) for what exists in the repo.
2. Only if step 1 found a STILL-OPEN or NEW finding, change the code that owns it: mechanical GEO files via the existing services/seo_fixer.py path into the served web root, hand-written answer-first/AEO and JSON-LD markup in the frontend source that renders the page (frontend/src or similar - identify in step 1). Add one byte-identical entry under '## [Unreleased]' in BOTH CHANGELOG.md and docs/changelog.md if any behaviour changed. If step 1 found nothing new, make zero file changes. Done when: Either the working tree is unchanged (no-change report), or the diff contains the fix plus `python scripts/check_changelog_parity.py` passes.

## Risks
- Signal-driven rule: a PR filed with no new findings since PR #2269 is wasted work; step 2 must be allowed to produce no changes.
- The platform API may be unreachable or return 404/429, leaving no audit scores to report.
- Brain-provider degradation (NVIDIA 'DEGRADED function', Google geo 400) has repeatedly failed planning; keep steps minimal to reduce exposure.
