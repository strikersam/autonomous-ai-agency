# Completed: December 2026

| # | Task | Status | PR / Branch | Notes | Updated |
|---|------|--------|-------------|-------|---------|
| 60 | Daily routine: fix `HarnessProfile.defaults()` UnboundLocalError on second call | `BUG_FIXED` (merged [#2171](https://github.com/strikersam/autonomous-ai-agency/pull/2171)) | `routine/daily-2026-12-20` | One-line `global` fix in `router/harness_routing.py`; regression tests `tests/test_harness_routing_cache.py`. | 2026-12-20 |
| 61 | Daily routine: Telegram workflow Reject called a method that does not exist | `BUG_FIXED` (merged [#2246](https://github.com/strikersam/autonomous-ai-agency/pull/2246)) | `routine/daily-2026-12-25` | New `WorkflowOrchestrator.reject` (rules in `services/workflow_run_guards.py`), ledger mapping for `cancelled`; tests `tests/test_telegram_wfo_reject.py`. | 2026-12-25 |
| 62 | Daily routine: the agent's `github_create_branch` / `github_open_pull_request` tools always failed with `TypeError` | `BUG_FIXED` | `routine/daily-2026-12-26` | `agent/loop.py` now calls the `_compat` (owner/name) methods, and `agent/branch_guard.py` covers both tools; tests `tests/test_github_tool_dispatch.py`. Merged in [#2276](https://github.com/strikersam/autonomous-ai-agency/pull/2276). | 2026-12-26 |
| 63 | Daily routine: Doctor deep scan `provider_chain` and `company_graph` always returned an import error | `BUG_FIXED` | `claude/upbeat-goodall-wx94f4` | `handlers/diagnostics.py` reads the env-configured provider chain and the company store; tests `tests/test_doctor_provider_and_company_checks.py`. | 2026-12-27 |
