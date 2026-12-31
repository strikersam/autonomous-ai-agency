# Plan: Replace the hardcoded secret literal in tests/test_state_persistence_offload.py with an env-var/fixture value and record the security fix in both changelogs.

Written by the agent on 2026-12-31; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`
- `tests/test_state_persistence_offload.py`

## Order of work
1. Open tests/test_state_persistence_offload.py and locate the module-level hardcoded secret (the SECRET = "sk-..." literal reported near line 20-22, used to exercise secret redaction). Replace the literal with a value built from os.environ.get("TEST_OFFLOAD_REDACTION_SECRET", "<non-secret-dummy>"), adding the `import os` if it is not already present, and keep the surrounding comment stating it is a test-only placeholder. Then verify the redaction tests that assert on this literal still pass (pytest -x for this module) and, if any assertion hardcodes the same string, make those assertions reference the same constant so there is a single source of truth. Add the byte-identical security entry under ## [Unreleased] in BOTH CHANGELOG.md and docs/changelog.md (rule 34) and confirm parity with `python scripts/check_changelog_parity.py`. Done when: No secret-shaped literal remains in tests/test_state_persistence_offload.py (secret comes from an env var with a non-secret fallback), `pytest -x` passes, and scripts/check_changelog_parity.py reports both changelogs identical under ## [Unreleased].

## Risks
- A redaction test may assert on the literal value; changing the constant without updating assertions would break the suite.
- Changelog entries must be byte-identical in CHANGELOG.md and docs/changelog.md or the parity check fails.
- The secret may be a deliberate fixture for redaction tests, so it must remain non-empty and clearly marked as a test-only placeholder.
