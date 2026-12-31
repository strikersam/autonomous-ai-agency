# Plan: Audit the company's SEO/GEO/AEO/AIO endpoints, patch the genuinely missing mechanical items in services/seo_fixer.py and the served web root, and record one byte-identical changelog entry.

Written by the agent on 2026-12-31; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`
- `frontend/public/home.html`
- `frontend/public/llms.txt`
- `frontend/public/robots.txt`
- `frontend/public/sitemap.xml`
- `services/seo_fixer.py`
- `tests/test_seo_fixer.py`

## Order of work
1. Run POST https://autonomous-ai-agency.strikersam.workers.dev/api/company/6a3cea2bd007e7483713fe65/seo/audit, then GET .../seo/audits to diff against the previous audit, and fetch the live /robots.txt, /sitemap.xml, /llms.txt and homepage. Compare each finding against the current contents of services/seo_fixer.py and frontend/public/ to decide which findings are genuinely missing locally. Record before-scores in the findings. Done when: A written list of new/still-open findings, each mapped to the exact local file (services/seo_fixer.py or frontend/public/<file>) that must change, plus the before audit scores.
2. In services/seo_fixer.py add the mechanical generators for whatever the audit says is missing (robots.txt with AI-crawler allowance, sitemap.xml, llms.txt, and any missing structured-data helpers), matching the existing class/type annotations exactly and avoiding duplicate fields; ship it with a matching pytest module so the pre-PR 'code changed without tests' check passes. Read the whole surrounding class first; the type annotation for target is str, not Path. Done when: services/seo_fixer.py imports and runs with no syntax/type errors, a tests/test_seo_fixer.py exists covering the new generator output, and pytest -x passes.
3. Update the served web root files frontend/public/robots.txt, frontend/public/sitemap.xml and frontend/public/llms.txt (create any that do not exist) so the live audit's open GEO findings are closed, and fix the non-mechanical findings (title, meta description, canonical, semantic landmarks, answer-first passages, FAQPage JSON-LD) in the served homepage HTML under frontend/public/. Done when: Each file is changed in the workspace; robots.txt allows the audited AI crawlers, sitemap.xml is valid and complete, llms.txt exists, and the homepage carries canonical plus Organization/WebSite/WebPage/BreadcrumbList/FAQPage JSON-LD.
4. Add exactly one new entry under '## [Unreleased]' in both CHANGELOG.md and docs/changelog.md, using the same date/structure as the existing entries and byte-identical in both files, matching only what the diff in steps 2-3 actually contains. Done when: python scripts/check_changelog_parity.py reports parity and the new entry text is identical (same whitespace, no extra blank line) directly under the '## [Unreleased]' header in both files.

## Risks
- Prior runs failed on edit-format and step-grading contracts, so each edit must be a real change to the named files
- services/seo_fixer.py edits previously caused syntax/type errors and now require a passing test module
- Live endpoints may be unreachable or JS-rendered; a 200 with no body must be treated as UNAVAILABLE
- Changelog entry must be byte-identical across both files or the step fails
