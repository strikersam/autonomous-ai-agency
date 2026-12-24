# Plan: Repair the half-written agent/research_signals module and its tests, make the dedupe test match real behaviour, and land byte-identical Unreleased changelog entries in both CHANGELOG.md and docs/chang

Written by the agent on 2026-12-24; the PR is reviewed against it.

## Files that change
- `AGENTS.md`
- `CHANGELOG.md`
- `CLAUDE.md`
- `agent/research_signals.py`
- `docs/changelog.md`
- `scripts/check_changelog_parity.py`
- `tests/`
- `tests/test_research_signals.py`

## Order of work
1. Read CLAUDE.md §1 rules 30-42, AGENTS.md, and the current on-disk state of agent/research_signals.py, tests/test_research_signals.py, CHANGELOG.md, docs/changelog.md and scripts/check_changelog_parity.py. Record exactly what prior truncated runs left behind (incomplete method bodies, dead `import time`, unterminated changelog bullet). Done when: A written inventory exists: which files are syntactically valid, which are truncated, and the exact dedupe semantics the module implements.
2. Rewrite agent/research_signals.py as ONE complete, syntactically valid file (write whole file, never append fragments): score normalization with bounded output, dedupe keeping the first occurrence per key, non-mutating input, SignalRecorder.record with a fully closed logger.info call and a return value. Drop the unused `import time`; keep only imports actually used. Match the repo's logging/error-handling conventions from ENGINEERING_STANDARDS.md. Done when: `python -c "import agent.research_signals"` succeeds; `python -m py_compile agent/research_signals.py` exits 0; no unused imports.
3. Decide dedupe semantics from the module's real implementation rather than the assumption baked into the failing test: if dedupe should keep the first occurrence per (source,id) and must not mutate the caller's list, fix the implementation in step 2; if the test's expectation contradicts the intended contract, correct the test. State the chosen contract in the test's docstring. Done when: test_dedupe_signals_keeps_first_occurrence_without_mutating_input passes and the contract it asserts is documented and intentional.
4. Complete tests/test_research_signals.py as a single whole-file write covering: score normalization bounds (0.0 and 1.0 clamps, empty/degenerate input), dedupe order and input non-mutation, recorder append behaviour, and the public API surface. Follow existing tests/ fixtures and conventions; no new dependencies. Done when: `python -m py_compile tests/test_research_signals.py` succeeds and `pytest tests/test_research_signals.py -q` passes fully (0 failures).
5. Run the full python suite to catch regressions from the new module (imports, package __init__ exposure) and fix anything broken. Done when: `pytest -x` exits 0.
6. Add ONE behaviour-changing entry under '## [Unreleased]' in CHANGELOG.md as a complete, terminated bullet describing the research-signal scorer/recorder and its tests. Write the bullet in a single atomic whole-block write so it cannot be truncated mid-word. Done when: CHANGELOG.md has exactly one new complete entry under '## [Unreleased]', ending in a proper period.
7. Mirror the identical block below the header comment in docs/changelog.md, byte-for-byte. Done when: `python scripts/check_changelog_parity.py` exits 0.
8. Final verification gate: byte-compile all changed python files, run the scoped tests, run the changelog parity check, and confirm no top-level module was added outside the agent package. Done when: All four gates green: compile, pytest, parity check, and changed-file list limited to the agent package plus the two changelogs.
9. Open the change as a pull request through the autonomy gate (propose only, never push to a protected branch or self-merge), then comment on the originating portfolio issue with the changed file paths, the tests added, the changelog entry, and the named larger follow-ups (e.g. persisted signal store, cross-source dedupe across runs, scoring heuristics validation). Done when: PR link recorded, issue commented with file paths and follow-ups, no direct commit or merge to a protected branch.

## Risks
- Prior runs produced truncated files; partial/appended writes must be avoided — use whole-file writes and compile immediately after each write.
- The dedupe test failure may be caused by the implementation, not the test; fixing the wrong side would entrench a wrong contract.
- Changelog parity can silently break if only one of the two files is edited or if a bullet is left unterminated.
- Adding a new module inside the agent package may require touching package __init__ exports; doing so could affect other importers.
