# Plan: Add tests/test_app_settings.py covering app_settings.py behaviour and record it in both changelogs.

Written by the agent on 2027-01-02; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`
- `tests/test_app_settings.py`

## Order of work
1. Locate app_settings.py (search the repo root and packages such as agent/, services/, tasks/ for the filename) and read it end to end, plus 2-3 existing tests/test_*.py files (e.g. tests/test_setup_local_models.py style) to copy the conventions: import path, fixtures, tmp dirs for any settings file path, no network. Record the exact public functions/constants and their real return shapes; every assertion written in step 2 must be derived from what the module actually does, not from assumptions. Done when: The full path of app_settings.py is known and its public API is enumerated.
2. Create tests/test_app_settings.py with unit tests for the real public surface found in step 1: defaults, load/save round-trip, environment-variable override, unknown/malformed input handling, and any validation/normalisation helper. Use tmp_path/monkeypatch for anything that touches disk or os.environ so tests are hermetic. Every assertion must pass against the module's current behaviour. Done when: `pytest tests/test_app_settings.py` passes with all tests green.
3. Read the '## [Unreleased]' sections of CHANGELOG.md and docs/changelog.md first, then add one identical 'Added' bullet describing the new app_settings test coverage to both files so the bodies below the header comment stay byte-identical (scripts/check_changelog_parity.py). Do not append a second copy if an equivalent line already exists — edit it in place instead. Done when: `python scripts/check_changelog_parity.py` reports no drift and there is no duplicate entry under ## [Unreleased].

## Risks
- app_settings.py location unknown until step 1; tests must import it by its real module path.
- Changelog parity/duplicate-entry gate: both CHANGELOG.md and docs/changelog.md need the identical entry, added in one step.
- Tests written from assumptions rather than the module's real behaviour would fail the sandbox's scoped test run.
