# Plan: Issue #2301 — Routine backlog — 2026-W53

## Source issue
- **Issue:** #2301 "Routine backlog — 2026-W53"
- **Week:** 2026-W53
- **Status:** Triage / planning

## Objective
Split the routine backlog items for week 2026-W53 into actionable sub-tasks, each with explicit file paths, and record the triage outcome in `docs/changelog.md`.

## Sub-tasks

### 1. Review deep-scan diagnostics fix (provider_chain / company_graph)
- **Description:** Verify the import-error fix in `GET /api/diagnostics/deep` for `provider_chain` and `company_graph` sections.
- **Files:**
  - `src/api/diagnostics/deep.py` (or equivalent diagnostics route module)
  - `tests/api/test_diagnostics_deep.py`
- **Acceptance:** Deep scan returns provider chain and company graph without import errors.

### 2. Sync docs/changelog.md with root CHANGELOG.md
- **Description:** Ensure `docs/changelog.md` mirrors root `CHANGELOG.md` per the changelog-gate requirement.
- **Files:**
  - `docs/changelog.md`
  - `CHANGELOG.md`
- **Acceptance:** Both files contain identical `[Unreleased]` entries; changelog-gate passes.

### 3. Triage remaining 2026-W53 backlog items
- **Description:** Review each remaining item in issue #2301, label, prioritize, and assign file paths.
- **Files:**
  - `docs/plans/2301-routine-backlog-2026-W53.md` (this plan)
  - `docs/changelog.md` (triage outcome entry)
- **Acceptance:** Every backlog item has a status (todo / in-progress / done / deferred) and linked file path(s).

### 4. Create plan document
- **Description:** Author this plan document with sub-tasks and explicit file paths.
- **Files:**
  - `docs/plans/2301-routine-backlog-2026-W53.md`
- **Acceptance:** Plan document exists and is referenced from issue #2301.

### 5. Update docs/changelog.md with triage outcome
- **Description:** Add an `[Unreleased]` entry summarizing the triage of issue #2301.
- **Files:**
  - `docs/changelog.md`
- **Acceptance:** Changelog entry created; root `CHANGELOG.md` kept in sync.

## Definition of done
- [ ] Plan document created at `docs/plans/2301-routine-backlog-2026-W53.md`
- [ ] All sub-tasks have explicit file paths
- [ ] `docs/changelog.md` updated with triage outcome
- [ ] `docs/changelog.md` synced with root `CHANGELOG.md`

## References
- Issue #2301: Routine backlog — 2026-W53
- Changelog gate: `docs/changelog.md` mirrors root `CHANGELOG.md`
