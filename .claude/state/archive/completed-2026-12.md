# Completed: December 2026

| # | Task | Status | PR / Branch | Notes | Updated |
|---|------|--------|-------------|-------|---------|
| 60 | Daily routine: fix `HarnessProfile.defaults()` UnboundLocalError on second call | `BUG_FIXED` (merged [#2171](https://github.com/strikersam/autonomous-ai-agency/pull/2171)) | `routine/daily-2026-12-20` | One-line `global` fix in `router/harness_routing.py`; regression tests `tests/test_harness_routing_cache.py`. | 2026-12-20 |
| 61 | Daily routine: Telegram workflow Reject called a method that does not exist | `BUG_FIXED` (merged [#2246](https://github.com/strikersam/autonomous-ai-agency/pull/2246)) | `routine/daily-2026-12-25` | New `WorkflowOrchestrator.reject` (rules in `services/workflow_run_guards.py`), ledger mapping for `cancelled`; tests `tests/test_telegram_wfo_reject.py`. | 2026-12-25 |
