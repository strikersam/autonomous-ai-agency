# Plan: Ship the smallest user-visible slice of Spec-MK style draft+target fusion for speculative decoding in the existing package, with tests and both changelog entries.

Written by the agent on 2026-12-24; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`

## Order of work
1. Discovery only (no edits yet): determine whether speculative decoding already exists. Search the repo for: 'speculative', 'draft', 'target model', 'acceptance rate', 'megakernel', 'tokens_per_step', 'lookahead'. Read CLAUDE.md §1 (all 44 rules), AGENTS.md codebase map and risky-module list, ENGINEERING_STANDARDS.md fixture/error-handling examples, and tasks/portfolio_intake.py to confirm how this initiative was materialized. Identify the single existing package/module that owns decoding strategy (likely under tasks/ or agent/ — do not create a top-level module) and name the exact file paths the slice will change. If the capability already exists end-to-end, record those paths and stop — change no files. Done when: A written list of the concrete file paths the slice will touch (existing files only), plus a verdict on whether the feature already exists.
2. Implement the smallest complete slice in the module found in step 1: a draft+target fusion configuration/validation path and one deterministic function that composes a draft proposal with a target verification step and reports acceptance statistics (speculative-decoding gain metric). Follow CLAUDE.md rules 30–33 for tests and ENGINEERING_STANDARDS.md for fixtures/log levels/error handling; add tests in the repo's existing tests/test_<module>.py convention for that module (same file if one exists, else the matching tests/test_<module>.py). No new top-level module, no GPU/kernel code, no larger follow-ups. Done when: pytest -x passes with the new test file; the touched files compile/import cleanly; no new top-level package added.
3. Add one behaviour-changing entry under '## [Unreleased]' in BOTH CHANGELOG.md and docs/changelog.md, byte-identical below the header comment, then run python scripts/check_changelog_parity.py to confirm parity. Done when: python scripts/check_changelog_parity.py exits 0 and both files carry the identical entry.

## Risks
- Initiative description is a paper title with no concrete requirements; scope must stay deliberately minimal (config + acceptance-stat helper), not a real fused kernel.
- Target file paths are unknown until step 1; if speculative decoding does not exist at all, the 'smallest complete slice' risks becoming a new module, which the task forbids.
- Provider/rate-limit failures in tool selection are the dominant historical failure mode here; keep the step count minimal.
- Changelog parity check will fail if either changelog is edited asymmetrically.
