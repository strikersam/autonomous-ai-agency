# Plan: Deliver the smallest user-visible slice of the 'Anthropic trust problem' initiative: give portfolio-initiative tasks verifiable provenance/trust metadata, with tests and changelog parity.

Written by the agent on 2026-12-24; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`
- `tasks/portfolio_intake.py`
- `tasks/service.py`
- `tests/test_portfolio_intake.py`

## Order of work
1. Analyze where initiative materialization and trust/verification already live before changing anything: read tasks/portfolio_intake.py (title/description building at lines 88-122, prompt body at 111), tasks/service.py around line 1874 where task descriptions are rendered, and search for existing trust/attestation/verification artifacts (grep for 'trust', 'provenance', 'verification', 'evidence', 'CLAUDE.md rule 34 changelog parity'). Confirm whether the repo already emits the trust metadata this initiative asks for; if so, stop and report the existing file paths and change no files. Done when: A short report names the real paths that build initiative task text and states whether trust/provenance metadata already exists; no files modified.
2. Implement the smallest slice in the existing package: extend the initiative task materializer in tasks/portfolio_intake.py so each materialized task carries explicit, verifiable provenance — source article/URL, score, WSJF, horizon, and the acceptance expectations (cite real changed paths, tests in tests/test_<module>.py, both changelogs). Keep it to the existing module; do not add a new top-level module. Add/extend tests/test_portfolio_intake.py covering the produced description fields, including the empty/missing-initiative-attribute default path already present at line 103. Run pytest -x on the touched tests. Done when: python -m pytest tests/test_portfolio_intake.py passes; the materialized Task description contains the provenance fields with sensible defaults when attributes are missing.
3. Add the identical behaviour-change entry under '## [Unreleased]' in CHANGELOG.md and docs/changelog.md (byte-identical body), then verify with python scripts/check_changelog_parity.py. Done when: python scripts/check_changelog_parity.py exits 0 and both files show the same entry under ## [Unreleased].

## Risks
- The initiative is an unscheduled evaluation prompt with no concrete spec — the smallest honest slice may turn out to be 'no change needed', in which case steps 2-3 must be dropped.
- Changelog parity check fails if the two changelog bodies differ by even whitespace.
- Provider/tool exhaustion or truncation can end the run mid-edit; keep the step-2 edit small and self-contained.
- Writing to agent/github_tools.py or agent/tools.py is not needed and would trigger risky review — avoid it.
