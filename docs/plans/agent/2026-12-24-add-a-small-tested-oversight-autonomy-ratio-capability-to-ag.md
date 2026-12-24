# Plan: Add a small, tested oversight/autonomy-ratio capability to agent/kpi.py and record exactly that behaviour in both changelogs.

Written by the agent on 2026-12-24; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `agent/kpi.py`
- `docs/changelog.md`
- `tests/test_kpi.py`

## Order of work
1. Read agent/kpi.py and any file that constructs AutonomySnapshot (search for 'AutonomySnapshot' and 'autonomy_ratio' across agent/, tasks/, frontend/). Then add ONE coherent, small feature to agent/kpi.py only: an oversight count on the snapshot plus two derived read-only properties `oversight_rate` and `autonomy_ratio`, each guarding against a zero/absent denominator (return None, not ZeroDivisionError) and clamping negative counts to 0. Do not rename or remove any existing field and do not change the existing 14-field constructor signature; add new members additively with defaults so all current call sites keep working. In the same step create tests/test_kpi.py using the fixture/log patterns in ENGINEERING_STANDARDS.md, covering: derived ratios for a normal snapshot, zero-division guard, negative-count clamping, and that existing fields are unchanged. The changelog wording in step 2 must be derived from what actually landed here, not from what was previously promised. Done when: `python -m pytest tests/test_kpi.py` passes; AutonomySnapshot's pre-existing fields are all still constructible positionally/by keyword as before.
2. Add a single byte-identical entry under '## [Unreleased]' in both CHANGELOG.md and docs/changelog.md describing only the behaviour actually implemented in step 1 (oversight counter + derived ratio properties with zero-division guard and negative clamping). If step 1 produced nothing, add no changelog entry at all. Verify parity with `python scripts/check_changelog_parity.py`. Done when: python scripts/check_changelog_parity.py exits 0 and both files carry one identical entry naming only shipped behaviour.

## Risks
- Previous run was rejected because the changelog described an OversightLedger/oversight_rate API that never shipped; this plan binds the changelog text to step 1's actual output.
- pytest was reported missing in the container ('No module named pytest'); if the test runner is unavailable, step 1's acceptance cannot be verified and the pre-PR test gate will fail again.
- Adding fields to AutonomySnapshot could break call sites that construct it positionally; the new members must be appended additively with defaults.
- kpi.py is consumed by dashboard/agent code; a full-file rewrite (as in the last attempt) hides real changes from review.
