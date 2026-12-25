# Plan: Add unit tests for telegram_inbound_handlers.py whose assertions are derived from the module's real behaviour, and record the coverage in both changelogs.

Written by the agent on 2026-12-25; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`
- `tests/test_telegram_inbound_handlers.py`

## Order of work
1. Read the inbound Telegram handler module in full (search the repo for a file named telegram_inbound_handlers.py, note its real package path) plus one existing neighbouring test in tests/ to copy the project's fixture/monkeypatch conventions from CLAUDE.md rules 30-33 and ENGINEERING_STANDARDS.md. Then create tests/test_telegram_inbound_handlers.py with one test per handler function, importing the module by its real dotted path. Every assertion must be derived from the source, not assumed: check the actual return type of big-paste handling (str vs pathlib.Path), whether save_paste returning None is treated as success or failure, whether background tasks are awaited or fire-and-forget, and whether unknown/unauthorised chat ids are dropped silently. Do NOT patch __builtins__.__import__ (that does not affect an already-imported module) and do NOT rely on file permission bits (tests may run as root) — force error paths by monkeypatching the module's own collaborators. Keep this first write to the simplest, highest-confidence tests (plain-text routing, unauthorised sender ignored, empty message) so the block is small enough to apply cleanly. Done when: tests/test_telegram_inbound_handlers.py exists and imports the handler module by its real path; its assertions match observable source behaviour rather than assumed defaults.
2. Append the remaining cases to tests/test_telegram_inbound_handlers.py: big-paste write success and write-failure (using monkeypatch.setattr on the module's paste-save collaborator, asserting exactly what the handler returns for None and for a path), paste read error (force via a monkeypatched reader that raises, not via chmod), execute-now command routing, and any command/parse-error branch. Use small append blocks only; no rewrites of step 1's content. Ensure no test sleeps to guess at background tasks — await the coroutine or await the created task handle the module actually exposes. Done when: pytest tests/test_telegram_inbound_handlers.py -v passes fully and covers every public handler function in the module.
3. Add one entry for the new test coverage under ## [Unreleased] in BOTH CHANGELOG.md and docs/changelog.md, byte-identical below the header comment, matching the wording style of recent test-coverage entries in those files. Done when: python scripts/check_changelog_parity.py exits 0.

## Risks
- Earlier attempts failed on file-write formatting (truncation / malformed blocks) — writes must use small append/edit blocks.
- Assumed semantics (str vs Path return, None-as-failure, background task timing) caused assertion mismatches in lost attempts; assertions must come from reading the source.
- Module may not be importable without telegram library installed; tests need the same import guard/exclusion pattern other telegram tests use.
