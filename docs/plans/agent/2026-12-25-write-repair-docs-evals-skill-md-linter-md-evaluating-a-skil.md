# Plan: Write/repair docs/evals/skill-md-linter.md evaluating a SKILL.md linter against our directive schema, with one byte-identical changelog entry added under ## [Unreleased] in both CHANGELOG.md and docs/

Written by the agent on 2026-12-25; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`
- `docs/evals/skill-md-linter.md`

## Order of work
1. Determine whether docs/evals/skill-md-linter.md exists in the working tree. If it exists, make targeted edits only: delete any stray closing tag at end of file, remove any unscreened external URLs or third-party package names that do not appear elsewhere in the repo, and replace them with neutral wording. If it does not exist, create it as an evaluation document: describe the general class of SKILL.md linters for the agent directive schema (role, priority, title, instruction), note that no specific upstream repo was verified (say so explicitly rather than naming a URL/package), and state what extending one would require and whether it is worth it. Follow CLAUDE.md rule 14: no external URLs, no identifiers absent from the rest of the repo. Done when: docs/evals/skill-md-linter.md exists, ends cleanly with no stray closing tag, and contains no external URLs or third-party package identifiers not present elsewhere in the repository.
2. Insert exactly one new bullet under the `## [Unreleased]` heading in BOTH CHANGELOG.md and docs/changelog.md, byte-identical between the two files (copy the exact line into both). Use the repo's existing entry format on a single line: `- **<Title>** (<YYYY-MM-DD>). <description>. (<files>)`, matching the format of neighbouring entries. Do not alter any other line, heading, or the header comment block. Verify with python scripts/check_changelog_parity.py. Done when: python scripts/check_changelog_parity.py passes and `diff` of the ## [Unreleased] sections of CHANGELOG.md and docs/changelog.md is empty.

## Risks
- Earlier runs repeatedly failed on SEARCH blocks anchored to '## [Unreleased]'; the heading may differ or appear more than once, so the exact surrounding lines must be read from the current file before editing.
- Earlier runs truncated output or emitted stray closing tags; keep edits small and single-line.
- The doc may already exist in the repo, in which case it must be repaired in place rather than replaced wholesale.
