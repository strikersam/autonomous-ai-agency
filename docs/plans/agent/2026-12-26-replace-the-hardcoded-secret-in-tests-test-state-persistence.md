# Plan: Replace the hardcoded secret in tests/test_state_persistence_offload.py with an environment-variable/fixture value, document it in .env.example, and record the security fix in both changelogs.

Written by the agent on 2026-12-26; the PR is reviewed against it.

## Files that change
- `.env.example`
- `CHANGELOG.md`
- `docs/changelog.md`
- `tests/test_state_persistence_offload.py`

## Order of work
1. Read tests/test_state_persistence_offload.py (especially line 1 and any module-level constant) to find the hardcoded secret/password literal, then replace it with os.environ.get("TEST_SECRET", "") or a clearly-named test fixture constant so no literal credential remains; grep the repo for the same literal elsewhere and remove it there too if present. Also add the corresponding TEST_SECRET entry to .env.example (append next to existing test/env entries, keeping the file's existing comment style). Verify with pytest tests/test_state_persistence_offload.py -v. Done when: No hardcoded secret literal remains in the test file; the value comes from os.environ.get("TEST_SECRET") or a fixture; .env.example lists TEST_SECRET; pytest tests/test_state_persistence_offload.py -v passes.
2. Append ONE byte-identical security entry under the existing ## [Unreleased] section of both CHANGELOG.md and docs/changelog.md (appended at the END of the Unreleased block, below every entry already there, not immediately after the heading). Wording must describe only what the diff shows, e.g. "Tests: removed hardcoded secret from tests/test_state_persistence_offload.py, now read from the TEST_SECRET environment variable". Run python scripts/check_changelog_parity.py to confirm parity. Done when: The same entry text appears exactly once in both files, appended at the end of the existing ## [Unreleased] block; scripts/check_changelog_parity.py exits 0.

## Risks
- The changelog entry is judged as a claim about the diff, so it must be provable by the changes (literal removed from an existing test file, not a new file).
- The test file may not exist at that exact path; if the path differs, locate it by searching for the secret literal before editing.
- Removing the literal could break tests that relied on a non-empty secret value; the env-var default must keep tests passing.
- Changelog entry inserted immediately after the heading rather than appended at the end of the Unreleased block has been rejected before.
