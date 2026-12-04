# NEXT_ACTION — updated 2026-12-04 (/drill, branch `chore/drill-2026-12-04-state`)

**What shipped:** the drill cleared the board. Every open PR and issue was merged or closed with a reason; the last merge was #2044 (`fd12678b`). `scripts/drill_inventory.py` reports 0 open items and no red workflows on master.

## Open items (need the operator)

1. Render backend deploy is manual: dispatch `deploy-backend.yml` to ship the merged backend changes (#2044, #2071, #2073, #2075 and others).
2. `GH_PAT` returns 401 and needs rotating.
3. The router does not keep `priority: 99` models out of unpinned requests (about 30 models; pre-existing).
4. Cost overrides use exact keys: an override on a canonical id does not reach its dotless alias. Below 272K, a one-sided `MODEL_COST_INPUT`/`MODEL_COST_OUTPUT` override still prices the unset side at $0 (pre-existing).
5. #2018 item 3 (fail-closed MCP gate) needs `agent/loop.py` (rule 40), so it was not done.
6. CLAUDE.md §2 still names the retired nemotron-3-super model.
7. The Telegram approve button says "Approved" even when the save failed.
8. `packages/ai/cost_tracker.py` is 796 of 800 lines and grows with every daily catalogue PR; split the price tables out before the next addition.
9. A local deflake of `tests/test_orchestrator_queue_race_fixes.py::test_late_success_of_a_failed_run_is_discarded` (wait on the late-finish event) was never opened as a PR. Master has had no red run for it in the last 60 runs, so it was left out.

---
