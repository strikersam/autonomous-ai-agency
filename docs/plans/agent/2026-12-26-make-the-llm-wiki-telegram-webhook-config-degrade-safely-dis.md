# Plan: Make the llm-wiki Telegram webhook config degrade safely (disable webhook + clear warning) when TELEGRAM_WEBHOOK_ENABLED is set but RENDER_EXTERNAL_URL is missing, prove it with a test, and record it 

Written by the agent on 2026-12-26; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`

## Order of work
1. Locate the code that raises/logs 'TELEGRAM_WEBHOOK_ENABLED is set but RENDER_EXTERNAL_URL is missing' by searching the repo for the exact strings TELEGRAM_WEBHOOK_ENABLED and RENDER_EXTERNAL_URL (expected under a backend config/settings module or an llm-wiki integration module; note the knowledge base records a prior PR #2265 claiming this exact fix landed — first verify whether the safe fallback already exists so this task does not duplicate it). Then implement idempotent validation: when the webhook flag is on and RENDER_EXTERNAL_URL is empty/whitespace, disable webhook registration, emit ONE warning per process (not per import/call) including the resolved reason, and otherwise keep existing behaviour; ensure the check runs once at settings load rather than at request time. Done when: The error path no longer aborts startup: with TELEGRAM_WEBHOOK_ENABLED set and RENDER_EXTERNAL_URL unset the app loads with the webhook disabled and a single WARN log line; with both set, behaviour is unchanged.
2. Add or extend the backend pytest coverage in the existing config/settings test module for that code path: assert (a) missing RENDER_EXTERNAL_URL disables the webhook without raising, (b) the warning is emitted exactly once for repeated config loads, (c) both variables present still enables the webhook. Follow the fixture and log-capture conventions in ENGINEERING_STANDARDS.md. Done when: pytest -x passes, including the new cases; running the new tests twice does not duplicate the log line.
3. Add one identical entry under ## [Unreleased] in both CHANGELOG.md and docs/changelog.md describing the safe webhook degradation and the de-duplicated warning, then confirm parity with `python scripts/check_changelog_parity.py`. Done when: scripts/check_changelog_parity.py exits 0 and both files carry the byte-identical entry.

## Risks
- Duplicate work: knowledge base records task_ee8357f205709e3e / PR #2265 as already fixing this exact warning — if that merged, steps 1-3 collapse to a no-op report.
- The offending code may live in an llm-wiki backend that is not in this repository at all; if the search finds no match, the task is unfixable here and should be reported rather than patched elsewhere.
- A cron '* * * * *' job re-fires this task every minute, so any change risks being applied repeatedly.
