# Plan: Replace the hard-coded secret in tests/test_state_persistence_offload.py with os.getenv("TEST_OFFLOAD_SECRET") plus a fallback dummy value, add documentation, verify no other hard-coded secrets remain

Written by the agent on 2026-12-31; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`
- `tests/test_state_persistence_offload.py`

## Order of work
1. Read tests/test_state_persistence_offload.py to see the exact current content of line 1 and any other literal secrets in the file. Done when: I can see the exact line 1 content and any other literal secrets in the file.
2. Replace the hard-coded SECRET value on line 1 with os.getenv("TEST_OFFLOAD_SECRET") plus a fallback dummy value, add an explanatory comment, and update any assertions that still expect the literal secret to expect the dummy fallback value instead. Done when: Line 1 uses os.getenv("TEST_OFFLOAD_SECRET") with a dummy fallback and an explanatory comment; no literal secret remains in the file; assertions match the dummy fallback value.
3. Run grep -R "SECRET\|PASSWORD\|API_KEY" -n . to verify no other hard-coded secrets remain in the repo. Done when: grep output shows no remaining hard-coded secrets (only the new os.getenv reference and any legitimate non-secret matches).
4. Run pytest -q to verify all tests still pass. Done when: All tests pass with no failures.
5. Add an identical Security entry under ## [Unreleased] in both CHANGELOG.md and docs/changelog.md, matching the existing entry format including the (YYYY-MM-DD) date suffix. Done when: Both changelogs have an identical Security entry under ## [Unreleased] with the correct date suffix format.

## Risks
- The test assertion may still expect the literal secret and must be updated to the dummy fallback value; changelog entries must be byte-identical across both files and match the existing date-suffix format.
