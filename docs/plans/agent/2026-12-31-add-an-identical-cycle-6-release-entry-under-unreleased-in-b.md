# Plan: Add an identical cycle-6 release entry under ## [Unreleased] in both CHANGELOG.md and docs/changelog.md.

Written by the agent on 2026-12-31; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`

## Order of work
1. Read the top of CHANGELOG.md and docs/changelog.md to see the exact ## [Unreleased] heading and following lines. Done when: Both files' Unreleased sections are visible with exact heading text and indentation.
2. Insert an identical release entry under ## [Unreleased] in both CHANGELOG.md and docs/changelog.md summarizing cycle-6 fixes, security changes, and test additions. Done when: Both files contain the same new entry directly under ## [Unreleased]; scripts/check_changelog_parity.py passes.

## Risks
- SEARCH/REPLACE must match exact bytes including indentation; must read current file content before editing.
