# Session Learnings

Append one entry per session using the format below.
Each entry compounds into a growing knowledge base for future sessions.

## Format

```markdown
## YYYY-MM-DD — <short title>

**Context:** What was being worked on.
**Mistake / Discovery:** What went wrong or what was learned.
**Correction:** What the right approach is.
**Pattern:** One-line rule to remember.
```

---

## 2026-12-05 — Knowledge base was write-only and fed by nobody

**Context:** The Knowledge screen (Docs, Sources, Activity, Graph) looked empty and useless.
**Mistake / Discovery:** No agent wrote to `wiki_pages`, `sources` or company `knowledge_items`; only a person or an SEO audit did. `KnowledgeItem` had no `company_id` while every store filtered on it, so company knowledge never reached the Graph tab (SQLite insert raised `KeyError`). Nothing read the knowledge base back into an agent's task, so even what was recorded taught the agency nothing. Four UI bugs hid the rest: the New-doc modal sat inside the Sources tab, doc cards had no click handler, activity rows ignored the stored `category`, search covered docs only.
**Correction:** `tasks/knowledge_capture.py` records every task that reaches `done` (hook in `TaskStore.update`, the one save every path to `done` ends in). `services/knowledge_base.py` imports repo docs at startup and refreshes them when they change, backfills finished tasks, and appends relevant knowledge to each task's instruction next to agent memory.
**Pattern:** A store nobody reads is not memory. Check both the write path and the read path before calling a knowledge feature done.

## 2026-12-05 — The pre-push hook does not run in a fresh clone

**Context:** Pushing the knowledge base fix from a cloud session.
**Mistake / Discovery:** `core.hooksPath` was unset, so `git push` ran no tests; the push only looked gated.
**Correction:** Run `git config core.hooksPath .claude/hooks` once per clone (CLAUDE.md §4), or run `pytest` explicitly before pushing.
**Pattern:** Check `git config core.hooksPath` before trusting a hook to gate anything.

## 2026-12-05 — The full pytest suite takes more than 25 minutes locally

**Context:** Verifying a change with `pytest -x` under a 25-minute timeout.
**Mistake / Discovery:** The run was killed at 54% and read as a hang; it was only slow. Mongo-backed tests and `tests/e2e` fail without a local MongoDB or a running app, and `tests/e2e/test_all_features.py` fails 11 tests on master too.
**Correction:** Use `--timeout=60` with verbose output to a file, split the suite by file when it exceeds the shell limit, and compare suspicious failures against the parent commit in a worktree.
**Pattern:** "Killed by timeout" is not "hung": look at the last test line before concluding anything.

## 2026-12-06 — The Verifier verdict gate reads a line that starts with `Verdict:`

**Context:** Auto-merge on PR #2086.
**Mistake / Discovery:** The PR body said `**PASS+NOTES**` inside a sentence; `.github/scripts/verifier_verdict.py` only matches a line that starts with `Verdict:`. A cancelled run of the same check (superseded by a newer run) shows a red X while the real status is green.
**Correction:** Put `Verdict: PASS <full commit id>` (or `PASS+NOTES`) on its own line; since 2026-12-25 it counts only for the commit it names. Re-run a cancelled job with `rerun-failed-jobs` rather than treating it as a failure.
**Pattern:** Write the verdict line in the exact form the gate parses.
