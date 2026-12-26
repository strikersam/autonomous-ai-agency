# Plan: Fix the Autonomous AI Agency public site's discoverability by ensuring the served web root ships crawler-permissive GEO files (robots.txt, sitemap.xml, llms.txt) and answer-first/AEO structured markup

Written by the agent on 2026-12-26; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`

## Order of work
1. Establish the real state of the served web root before changing anything: list frontend/ (and frontend/public or any static dir the app mounts), and read the existing robots.txt, sitemap.xml and llms.txt plus the root HTML/index template. Do not assume the prior run's edits are present — the previous attempt applied step 1 only and its copy is lost. Record which of the three GEO files exist and what their content is. Done when: The served web root path is confirmed and the current on-disk content of robots.txt/sitemap.xml/llms.txt is known (present or absent).
2. Write the mechanical GEO files into the served web root found in step 1: robots.txt that explicitly allows the AI crawlers (GPTBot, ChatGPT-User, ClaudeBot, Claude-Web, anthropic-ai, CCBot, PerplexityBot, Google-Extended, Bytespider) with no blanket Disallow, plus a Sitemap: line pointing at the live origin https://autonomous-ai-agency.strikersam.workers.dev; a valid sitemap.xml listing only routes that actually exist in the frontend router; and an llms.txt with a plain-language company summary, capabilities and canonical URLs so AI systems can cite the site. Serves priority 1 (SEO/GEO) directly. Done when: robots.txt permits the named AI user-agents, sitemap.xml parses as valid XML with no 404 routes, llms.txt exists and is non-empty at the served web root.
3. Add the AEO/AIO markup by hand in the existing served root HTML or page component (the one that renders the site root): a single JSON-LD script containing Organization, WebSite, WebPage, BreadcrumbList and FAQPage types, and answer-first passages / an FAQ block whose text matches the FAQPage schema. Reuse the existing markup location rather than introducing a new file or package. Serves priorities 1 (AEO/AIO) directly. Done when: The served landing page emits one valid JSON-LD graph covering Organization, WebSite, WebPage, BreadcrumbList, FAQPage, and the visible FAQ text matches the structured data.
4. Add one byte-identical entry under ## [Unreleased] in both CHANGELOG.md and docs/changelog.md (CLAUDE.md rule 34) describing the GEO/AEO files now served for the public site. Done when: python scripts/check_changelog_parity.py passes and both files carry the same entry.

## Risks
- The served web root may not exist in this repository at all (site could be served from platform-side content or a connected repo not checked out here); steps 2-3 then have nothing to edit and the run is signal-driven no-change.
- The previous attempt's edits are absent from the workspace, so relying on its described file contents would produce incorrect SEARCH/REPLACE anchors.
- Adding a sitemap with routes that do not exist would make discoverability worse, not better.
- Duplicate JSON-LD script blocks or duplicated schema fields (a past trap when appending to an existing model/markup block) would produce invalid structured data.
- Provider exhaustion / degraded brain functions can abort the run mid-step regardless of plan quality.
