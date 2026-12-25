# Plan: Emit the TELEGRAM_WEBHOOK_ENABLED / RENDER_EXTERNAL_URL configuration warning exactly once per process, prove it with a test, and record it in both changelogs.

Written by the agent on 2026-12-25; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `backend/server.py`
- `docs/changelog.md`

## Order of work
1. Read the code around backend/server.py:1641 (the string "TELEGRAM_WEBHOOK_ENABLED is set but RENDER_EXTERNAL_URL is not — ") to find every call site that can log it during startup — likely two independent env-validation blocks (a Telegram webhook check and a generic required-env check). Then make the emission single-shot without changing the message text: introduce one module-level guard in backend/server.py, e.g. `_WARNED_KEYS: set[str] = set()`, and a small helper `_warn_config_once(key: str, message: str) -> None` that returns early when `key` is already in the set and otherwise logs at the existing level. Replace every duplicate emission site of this warning with a call to that helper. Do NOT invent a new variable name like `_TELEGRAM_WEBHOOK_ENV_WARNED` before checking the file — copy the surrounding lines exactly from the current file for any search/replace. Add a test in the existing backend test module that imports the server module, resets the guard, calls the validation function twice under the same env, and asserts the warning is logged exactly once (use the project's log-capture fixture style from ENGINEERING_STANDARDS.md); discover the correct existing test file with search_code for 'TELEGRAM_WEBHOOK_ENABLED' or 'RENDER_EXTERNAL_URL' under tests/ rather than assuming a path. Done when: The warning text still appears verbatim once per process; no duplicate log line at startup (grep the startup log for the message returns one line); the new test fails before the guard change and passes after; `pytest -x` is green.
2. Add a single byte-identical entry under `## [Unreleased]` in BOTH CHANGELOG.md and docs/changelog.md describing the fix (duplicate TELEGRAM_WEBHOOK_ENABLED / RENDER_EXTERNAL_URL startup error now logged once). Insert it with a small, uniquely-anchored search/replace — anchor on the full unique first bullet line under the `## [Unreleased]` heading in each file, never on the bare heading `## [Unreleased]` which occurs many times. Run `python scripts/check_changelog_parity.py` to confirm the two blocks are identical. Done when: `python scripts/check_changelog_parity.py` exits 0 and both files carry the same new Unreleased entry.

## Risks
- The warning may be produced in more than one place, or in a shared env-validation helper outside backend/server.py; search_code for the message text before editing.
- Search/replace failures on changelogs because '## [Unreleased]' is not unique — must anchor on unique neighbouring text.
- Suppressing the warning process-wide could hide a genuine second misconfiguration reported with a different key; the guard must be keyed per configuration key, not global.
- The prior attempt's edits were lost; current files must be read fresh and no assumption carried over.
