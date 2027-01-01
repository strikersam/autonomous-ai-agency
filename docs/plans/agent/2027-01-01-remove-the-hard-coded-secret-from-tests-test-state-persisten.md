# Plan: Remove the hard-coded secret from tests/test_state_persistence_offload.py by sourcing it from an environment variable with a dummy fallback, keep the file's tests green, and record one changelog entry

Written by the agent on 2027-01-01; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`
- `tests/test_state_persistence_offload.py`

## Order of work
1. Read tests/test_state_persistence_offload.py in full. Replace the hard-coded literal secret/password/token defined at the top of the file with os.getenv("TEST_OFFLOAD_SECRET", "<dummy-fallback>") (and os.getenv("TEST_OFFLOAD_TOKEN", ...) if a second literal exists there), adding a short comment above explaining that the value is not stored in source. Because the constants now resolve to the fallback, every assertion in the file that compares against the old literals (e.g. the 'hunter2hunter2hunter2' check in test_secrets_are_redacted_before_the_db_write) must be updated to reference the module constant / dummy fallback instead of the removed literal, so the whole module passes. Then run the repo-wide grep for 'SECRET\|PASSWORD\|API_KEY' described in the task and, if any other real hard-coded credential is found outside tests/fixtures, note it in the changelog entry wording rather than silently changing other modules. Verify with pytest -q on this test module. Done when: No literal secret remains at the top of tests/test_state_persistence_offload.py; SECRET/TOKEN come from os.getenv with a dummy fallback; pytest -q on this module passes 100% including test_secrets_are_redacted_before_the_db_write.
2. Read the '## [Unreleased]' section of CHANGELOG.md and of docs/changelog.md first. If a '### Security' subsection already exists under '## [Unreleased]', add the new bullet INSIDE that existing subsection; otherwise create one subsection matching the neighbouring heading style. Write exactly one bullet per file, matching the existing entry format (bold title, then the '(YYYY-MM-DD)' date suffix used by neighbouring entries). Do not append a second '### Security' heading and do not place the date suffix at the end of the sentence. Then run python scripts/check_changelog_parity.py and fix until the two files are byte-identical below the header comment. Done when: Exactly one bullet describing the secret removal exists under '## [Unreleased]' in each file, with a single '### Security' heading, date suffix format matching neighbours, and python scripts/check_changelog_parity.py exits 0.

## Risks
- Changelog edits have repeatedly produced duplicate '### Security' headings or mismatched date formats; the section must be read before editing, never appended blind.
- Changing the SECRET constant can break assertions that compare against the old literal, failing scoped tests.
- The repo-wide secret grep may surface other files; out-of-scope changes would create unrelated-file churn and judge rejection.
