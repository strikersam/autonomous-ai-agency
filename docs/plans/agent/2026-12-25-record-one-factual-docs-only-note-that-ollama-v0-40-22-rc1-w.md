# Plan: Record one factual, docs-only note that Ollama v0.40.22-rc1 was released, with byte-identical changelog parity and no dependency or code changes.

Written by the agent on 2026-12-25; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`
- `docs/trends.md`

## Order of work
1. Make exactly one docs change and nothing else: (a) ensure docs/trends.md exists and contains EXACTLY ONE line '2026-12-24: Ollama v0.40.22-rc1 released (pre-release); no action taken — pinned version unchanged pending stable release.' — if the file already exists and already contains that line, do NOT touch it (no duplicate); if it exists without the line, append the single line once; if it does not exist, create it with a one-line markdown title header followed by that single line. (b) Add ONE new entry line whose text after the bullet marker is byte-identical to the trends.md line above, under the existing '## [Unreleased]' section of BOTH CHANGELOG.md and docs/changelog.md. First read both changelog files to copy the '## [Unreleased]' heading and surrounding list formatting verbatim (the heading string does not appear literally as '## [Unreleased]' in every file, so copy the exact line from the file being edited); do not add, reword, reorder or delete any other changelog line, and do not touch dependencies, requirements, workflows or any Python/JS code. Then run 'python scripts/check_changelog_parity.py' to confirm parity. Done when: git diff shows only these three files; the Ollama v0.40.22-rc1 note appears exactly once in docs/trends.md and once in each changelog file, with identical entry text under the existing Unreleased section; scripts/check_changelog_parity.py exits 0; no non-docs file is modified.

## Risks
- docs/trends.md may already contain the note from a previous run, so a blind append would create a duplicate (this is what failed before) — the step must check for the existing line first.
- The changelog heading text may differ from the literal '## [Unreleased]' (0-match search failures occurred before); the heading and bullet formatting must be copied verbatim from each file.
- Unrelated changelog entries from earlier attempts may already be present in the working tree; the step must not expand to clean them up, only add the single new entry.
