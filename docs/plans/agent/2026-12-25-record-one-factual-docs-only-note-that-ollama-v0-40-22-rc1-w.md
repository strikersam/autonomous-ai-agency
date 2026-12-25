# Plan: Record one factual docs-only note that Ollama v0.40.22-rc1 was released, with changelog parity, and no dependency or code changes.

Written by the agent on 2026-12-25; the PR is reviewed against it.

## Files that change
- `docs/changelog.md`
- `docs/trends.md`

## Order of work
1. Read docs/changelog.md to find the exact text under ## [Unreleased] and confirm docs/trends.md state. Done when: I can see the exact lines under ## [Unreleased] in docs/changelog.md and whether docs/trends.md exists and its contents.
2. Ensure docs/trends.md contains exactly one dated note line: '2026-12-24: Ollama v0.40.22-rc1 released (pre-release); no action taken — pinned version unchanged pending stable release.' Create the file if missing; if it exists with duplicates, deduplicate to exactly one line. Done when: docs/trends.md contains the note exactly once and no duplicate.
3. Add one matching one-line entry to docs/changelog.md under ## [Unreleased], byte-identical to the trends.md note. Done when: docs/changelog.md has exactly one new entry under ## [Unreleased] matching docs/trends.md byte-for-byte.

## Risks
- Duplicate note lines in docs/trends.md from prior failed attempts must be deduplicated to exactly one.
- SEARCH text must match the current file exactly, including indentation, or the edit will match 0 places.
