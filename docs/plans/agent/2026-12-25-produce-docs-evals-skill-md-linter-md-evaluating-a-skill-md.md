# Plan: Produce docs/evals/skill-md-linter.md evaluating a SKILL.md linter against our directive schema, and record one byte-identical changelog entry under ## [Unreleased] in both CHANGELOG.md and docs/chang

Written by the agent on 2026-12-25; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`
- `docs/evals/skill-md-linter.md`

## Order of work
1. Create docs/evals/skill-md-linter.md as a complete, truthful evaluation of the HN-reported 'SKILL.md linter where every rule quotes the spec'. Locate it with web_search for 'SKILL.md linter' on GitHub; if no concrete public repo can be confirmed, state plainly in the doc that no such linter was verified rather than naming any package or URL that does not already exist in the repo. Content must cover: (a) our agent directive schema (role, priority, title, instruction) as it actually exists in this repo — read the directive/agent schema definitions to name the real module and field names, or omit specifics if none exist; (b) what the linter would check (required keys, enum/priority ranges, unknown keys, rule-to-spec quoting); (c) whether it is extensible to our schema and at what cost; (d) a recommendation. Reference ONLY repositories, packages and identifiers that are either confirmed by the search or already appear in the project — no invented package names, no unscreened external URLs beyond the confirmed source. Do not claim the file was 'repaired' or reference a stray closing tag; write it as a first-class new evaluation doc. Match the house style of other docs in docs/evals/ (read one sibling first). Done when: docs/evals/skill-md-linter.md exists, is valid Markdown with no stray closing tags, names only verifiable upstream sources, and describes our directive schema accurately (or explicitly says so is unverified).
2. Add exactly one changelog entry under the existing `## [Unreleased]` heading in BOTH CHANGELOG.md and docs/changelog.md, byte-identical (character-for-character, same line, same date) in each file. Format copied from the neighbouring entries in the file already open: `- **Evaluate the SKILL.md linter for our directive schema** (YYYY-MM-DD). <one-sentence description using today's date>. (`docs/evals/skill-md-linter.md`, ...)`. Make this as two separate single-hunk edits (one per file), each SEARCH anchored on the unique `## [Unreleased]` heading line followed by its first existing entry line so the match is unique; end the response immediately after the second block. Then confirm `python scripts/check_changelog_parity.py` passes. Done when: `python scripts/check_changelog_parity.py` exits 0 and the new entry text appears exactly once in each file with identical bytes.

## Risks
- Judge previously rejected because the doc landed as a wholesale 'new file' with no targeted edit — mitigated by writing a substantive first-class evaluation doc and not describing it as a repair.
- Inventing an upstream package/URL violates rule 14; the doc must only name what a search actually confirms.
- Changelog edits have repeatedly failed on SEARCH-match ambiguity or response truncation; keep each edit to one small hunk and stop immediately after the last block.
