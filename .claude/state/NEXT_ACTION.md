# NEXT_ACTION — updated 2027-01-01 (handover to other agents)

**Start here:** [`docs/handoff/2027-01-01-agency-robustness.md`](../../docs/handoff/2027-01-01-agency-robustness.md). It lists the open pull requests and the next robustness and autonomy tasks in order, with files, checks and what needs the owner.

# NEXT_ACTION — updated 2027-01-01 (daily routine, branch `claude/upbeat-goodall-28q419`)

**What shipped (PR open):** `POST /api/diagnostics/fix` with `clear_cooldowns` failed on every call (`asyncio.run` inside the server loop) and returned the exception text; it now works and hides it. Tests: `tests/test_doctor_clear_cooldowns.py`. Open items: the 2026-12-26 list below. New one: `restart_ollama` and `restart_background` in `handlers/diagnostics.py` still block the event loop and return exception text.
# NEXT_ACTION — updated 2026-12-31 (paid audits, branch `paid-audit-checkout`)

**State:** the €199 audit checkout works in test mode behind `AUDIT_PAYMENTS_ENABLED`, off by default (Company → Paid audits, `/v6/audits`). Known limits: public GitHub repositories only; no emails, invoices or public page. **Next:** the operator shows the sample report to 5–10 businesses, sets `PAYPAL_SANDBOX_CLIENT_ID`/`_SECRET` on Altare for a sandbox payment, and asks an accountant about the Partita IVA. Real payments need a registered seller, a PayPal Business account and a separate reviewed change.

# NEXT_ACTION — updated 2026-12-31 (branch `master-lfzqan`, merged as PR #2356)

**On the branch:** every completed model call is stored (`packages/ai/usage_ledger.py`) and feeds the token and cost figures on Home, Logs, Providers and Runs; Wrangler pinned to 4.177.0 so `/` serves the indexable landing page; C-Suite answers no longer echo the last ask and say when web research was empty. Known limits: calls made before this ships are not backfilled; the failover path still does not charge the per-agent daily budget (`record_agent_spend`), because that would change when agents get blocked. **Next:** operator decides on a PR, then on selling a fixed-price SEO/AI-visibility audit (no payment integration exists yet). After the deploy, check that `/` no longer carries `noindex`.

# NEXT_ACTION — updated 2026-12-27 (triage routine, branch `claude/nice-brahmagupta-53e9ex`)

**What shipped (PR open):** the Redis address is masked in the shared-state startup log, and `redact_connection_url` / `redact_secrets` cover database passwords holding `/` or `@`. Tests: `tests/test_company_graph_store_credential_redaction.py`. Known limit: `http(s)` addresses keep the narrower rule.

# NEXT_ACTION — updated 2026-12-27 (daily routine, branch `claude/upbeat-goodall-wx94f4`)

**What shipped (PR open):** the `provider_chain` and `company_graph` sections of the Doctor deep scan (`GET /api/diagnostics/deep`) always returned an import error; they now read the env-configured provider chain with real cooldowns, and the company store. Tests: `tests/test_doctor_provider_and_company_checks.py`. Open items: the 2026-12-26 list below (item 2 is now reduced to the two names it still lists).

# NEXT_ACTION — updated 2026-12-26 (daily routine, branch `routine/daily-2026-12-26`)

**What shipped (PR open):** the agent's `github_create_branch` and `github_open_pull_request` tools raised `TypeError` on every call; they now reach GitHub, and `agent/branch_guard.py` checks their branch. Tests: `tests/test_github_tool_dispatch.py`. Known limit: a pull request opened with this tool skips `agent/pr_gate.py`; in this repository CI, the verifier verdict and the merge gate still apply.

# NEXT_ACTION — updated 2027-01-01 (branch `claude/vibrant-gauss-4jvz7f`)

**What was done (PR #2379):** the SEO fixer reads tags with `services/seo_tags.py` instead of `<tag[^>]*>`, never guesses a language, leaves bound and templated attributes alone, and gives a neutral header list when several hosts are configured. Tests: `tests/test_seo_fixer.py`. Known limits. Text that is not a live tag can still be changed: tags inside a Jinja `{# #}` comment, `src="//..."` and `href="//..."` in scripts, comments and templated attributes (the older rewrite to `https://`), and the malformed template cases listed in PR #2379. A fix is missed: everything after a self-closed `<title/>`, `<iframe/>` or `<style/>` (also in an `<svg>`) is skipped, and so is a tag whose end is unclear (a template expression with markup and the same quotes as the attribute around it).

## Open items found 2026-12-27 (by the independent verifier, not fixed)

1. `handlers/diagnostics.py::_fix_clear_cooldowns` calls `asyncio.run` from the running server loop, so `POST /api/diagnostics/fix` with `clear_cooldowns` always fails, and it returns the exception text to the client.

## Open items (found with `pylint --enable=E1101,E1120,E1123,E0611`, read but not fixed; one fix per run)

1. `agent/prompts.py` offers `github_get_issue`, `github_comment_on_issue`, `github_close_issue` and `github_merge_pull_request`, but `agent/loop.py::_dispatch_tool_unguarded` has no branch for them, so by reading they end in "Unsupported tool" (the methods exist in `agent/github_tools.py`). Decide per tool: dispatch it, or stop offering it. Merging is refused for agents anyway, so stop offering that one.
2. `services/workflow_orchestrator.py` (`router.health.check_all_providers`), `runtimes/control.py:191`: names that do not exist, hidden by a broad `except`, so these checks report an error or a default.
3. `services/skill_bindings.py:861`: `HarnessType` does not exist, so the `ecc-harness-patterns` skill cannot run.
4. `setup_local_models.py` ends in `setup.r` (truncated) and `scripts/local/start_tunnel.py` lacks `import os`: both fail when started. Nothing in the repo calls them.
5. The dashboard API has no way to reject a workflow run, only to approve it.
6. With `STORAGE_BACKEND=sqlite`, `packages/storage/sqlite.py` does not list `orchestrator_checkpoints`, so workflow approvals (default flags) and rejections cannot be saved. Listing it also turns on restart recovery there, so it needs its own change.
7. `POST /api/workflow/orchestrator/runs/{id}/resume` on a rejected run: the durable queue refuses it (ledger state is final), but by reading the route it answers 200, not 409.
8. `telegram_bot.py::_reject_wfo_run`: when a Reject is refused as "already approved" and that approval then fails to save, the refusal can overwrite the message that brings the buttons back. The run state stays correct (rare, needs overlapping taps).
9. Test order pollution: with `pytest -n 4 --dist loadfile`, two tests each in `tests/test_agent_delegation_edge.py` and `tests/test_agent_free_brain.py` failed because brain-provider state leaked from another file; both files pass alone.

# NEXT_ACTION - 2026-12-20 (Qwen4 durable agency burn-in + /drill)

**Current state:** Local `.env` is configured for installed `qwen4:35b-a3b-q4_K_M`; local inference and health checks returned HTTP 200. Chrome is now unlocked and usable. Traced the hosted task mismatch to `resolve_provider_for`: saved NVIDIA role config preempted the live Home PC provider. Added a local-first precedence fix and a regression test that failed before the change; the operator brain suite passed (15 tests), and the combined operator/failover suite passed (62 tests). Independent verifier is reviewing the diff. No hosted persisted task completion is verified yet, so burn-in remains 0/10.

**PR / drill:** #2169 is merged into master; independent verifier verdict was `PASS+NOTES`, and all relevant post-merge runs are now complete and green at `2f863927`: CI, browser E2E, live server E2E, regression, security, Cloudflare deploy, Codespaces prebuild, verifier and autonomous-agent runs. `python scripts/drill_inventory.py` reports 0 open PRs, 0 open issues, master CI green and no red scheduled/branch workflows.

**Next:** (1) unlock the Windows desktop so Chrome settings can be changed; (2) fix hosted task brain selection to include/use the reachable Home PC Qwen4 provider and confirm a Langfuse task trace; (3) run real persisted agency tasks with Qwen4 and cloud-provider handoffs, recording each durable task id and DONE state until ten consecutive tasks pass. Do not count local cycles, unit tests or synthetic/demo runs toward the ten.
---
# NEXT_ACTION — updated 2026-12-20 (daily routine, branch `routine/daily-2026-12-20`)

**What shipped (PR open):** `router/harness_routing.py::HarnessProfile.defaults()` assigned `_cached_profiles_key` without a `global`, so every call after the first raised `UnboundLocalError` (ruff F823). Added it to the `global` statement; regression tests `tests/test_harness_routing_cache.py` (3, all fail on the old code). Verifier: PASS.

## Open items

1. `ruff --select F821` items from 2026-12-14 are still open (`agent/hermes_prompt.py:132`, `agents/seo_portfolio_bridge.py:228`, `backend/admin_local_brain_router.py:51`, `scripts/local/start_tunnel.py:45,85`, `agent/loop.py:63`); `scripts/_provider_policy_code.py` is a code fragment with no imports at all — check whether it is used or dead.
2. `router/harness_routing.py` reads `os.environ` outside a config module (rule 5); not changed today.

# NEXT_ACTION — updated 2026-12-14 (daily routine, branch `routine/daily-2026-12-14`)

**What shipped:** `workflow/phases.py::run_slice_verify` was missing `import shlex`, so every CRISPY slice verification command failed with `NameError` and every slice failed verification. Added the import and moved each `subprocess.run` off the event loop (`asyncio.to_thread`); regression test `tests/test_workflow_slice_verify_exec.py` (3, all fail on the old code).

## Open items

1. `ruff --select F821` still reports other undefined names, not fixed today (one fix per run): `agent/hermes_prompt.py:132` (`re` in `parse_tool_call_from_chatml`, no callers found), `voice/memory_kernel.py:66` and `telegram_bot.py:821` (string/deferred annotations only), `agents/seo_portfolio_bridge.py:228`, `backend/admin_local_brain_router.py:51`, `scripts/local/start_tunnel.py:45,85`, `agent/loop.py:63`. Triage each for runtime reachability.
2. The session container had no Python deps installed; `pip install -r requirements.txt` was needed before pytest could import conftest.
# NEXT_ACTION — updated 2026-12-18 (branch `feat/local-first-durable-agency`, draft PR)

**What shipped (draft, not merged):** local-first privacy modes and billing classes; composition worker with lease, fencing, crash recovery, approval and provider waits; fleet pause/resume/drain; bound composition approvals; local inference status and warm-up; QA incident workflow with a real kill-and-recover demo; durable orchestrator queue on by default. Audit, ADRs, runbooks in `docs/`.

## Pending work: step-by-step plan

**Read `docs/plans/2026-12-14-local-first-durable-agency-followups.md`.** Each task lists the files, the change, the test and when it is done.

- Group A (operator, before merge): A1 set `PROVIDER_PRIVACY_MODE=local_first_free_cloud` on the cloud deploy; A2 decide CI autofix paid use; A3 review default changes; A4 fix the stale token in the `origin` URL and add the `workflow` scope to `gh`.
- Group B (code): B1 Doctor run-durability check; B2 redact numeric secrets; B3/B4 Telegram sends through the ledger; B5 bounty GitHub writes through the ledger; B6 bind denials to the approval record; B7 verify recovery on a real MongoDB; B8 embedding model (operator).

Review status (PR #2146, 2026-12-18): seven CodeRabbit rounds addressed (last commits 38596e8a,
6cd84a2e, 26d29b85, 0d3300e5, 74125a09, ab993c02; master merged at 8a17d22d and 80eca203).
Independent verifier: FAIL on 6cd84a2e (router Ollama ids free on any host when billing.yaml is
unreadable), fixed in 0d3300e5, then **PASS+NOTES on 74125a09**; ab993c02 is a changelog-only
wording fix from its notes. The verdict comment is on the PR. B12 (plain approvals bound to the
workflow) is done. Follow-ups B1-B5, B9-B11 and B13 were done in the same PR on 2026-12-18 (B4
approved by the owner). Still open: B8 (operator decides on an embedding model) and remaining group A operator actions. PR #2146 merged 2026-12-18 (c88ea9cf). The backend is hosted on Altare (Render retired); `deploy-backend.yml` now only verifies the Altare build. A1 was set by the owner in Platform controls on 2026-12-19. B7 was completed in PR #2156: the 17 two-worker recovery tests pass on a real MongoDB in CI. Still open: a separate PR proposing `RUNS_RECOVERY_ENABLED` on by default, B8 (operator decides on an embedding model), and remaining group A operator actions. Local-test caveats: run suites with `SQLITE_DB_PATH` on a temp file (the
shared `.data/agency.db` hangs task API tests), and `test_from_env_includes_windows_server` fails
in this checkout only because `.env` sets `INCLUDE_LOCAL_FALLBACK`.

The PR stays a draft until the operator says to continue.
# NEXT_ACTION — updated 2026-12-18 (daily routine, branch `routine/daily-2026-12-18`)

**What shipped (PR open):** backlog #2144 item 1, error half: a raising routed call now marks its `llm.chat` span with status ERROR and `error.type` (the class name only, never the message). Tests are in `tests/test_llm_tracing.py`, and 3 of them fail on master. Verifier: PASS+NOTES.

## Open items

1. The rest of #2144 item 1 (`llm.cost_usd` and `gen_ai.request.model` on successful spans) is not done. `traced_chat_completion` gets no payload, so the request model needs a signature change at `packages/ai/router.py:1631`.
2. #2144 items 2–4 are open. Item 5 needs operator approval (risky auth modules).
3. #2147 (slice-verify `shlex` fix) is open and `blocked`. Check its CI and review state.

# NEXT_ACTION — updated 2026-12-08 (daily routine, branch `routine/daily-2026-12-08`)

**What shipped:** backlog #2094 item 2: `agent/pr_gate.py::review_policy` also reads `REVIEW.md` in the folders above each changed file, and `_judge_brief` passes the applied changed files. Tests: 5 new in `tests/test_agent_pr_gate.py`. Verifier: PASS+NOTES.

## Open items

1. Backlog #2094 item 1 (Anthropic 5m/1h cache-write pricing) is still open. It needs a new parameter threaded through `cost_for_tokens`, `record_usage` and the router cost hook.
2. `tests/test_auth_me_regression.py::TestBackendAuthMe::test_valid_token_returns_user_profile` errors locally with no MongoDB on localhost:27017. It errors on clean master too, so it comes from the environment and is not a regression.
3. The 2026-12-07 open item 1 (`routine/daily-2026-12-07` branch with no PR) is unchanged.

# NEXT_ACTION — updated 2026-12-07 (daily routine, branch `routine/daily-2026-12-07-compaction-event`)

**What shipped:** PR #2114 — backlog #2094 item 3: a failed context compaction in `AgentRunner._compact_history` now appends a `compaction_failed` session event (history length + exception class only). Regression test `tests/test_compaction_failed_event.py`. Verifier: PASS+NOTES.

## Open items

1. Another session pushed `routine/daily-2026-12-07` today (`1692f58`, cost_tracker price tables refactor) with no PR open; left untouched. Decide whether to open a PR for it or delete it.
2. Backlog #2094 items 1 (Anthropic 5m/1h cache-write pricing) and 2 (folder-level REVIEW.md in the PR gate) are still open.
3. The full pytest suite takes ~37 min, so the pre-push hook exceeds a 30-min tool timeout; run pushes with a longer timeout.

# NEXT_ACTION — updated 2026-12-06 (daily routine, branch `routine/daily-2026-12-05`)

**What happened:** no new fix today. #2080 (Telegram "Approved" correction) had auto-merge on but was stuck on a merge conflict with master; master was merged in cleanly (`34eb85d`). All 9 required checks are green on the head. It is still `blocked` only because branch protection requires conversation resolution and the CodeRabbit "Major" thread (item 4 below) is deliberately open.

**Operator decision needed:** either resolve that thread (accepting the pre-existing race as a follow-up) so #2080 auto-merges, or ask for the approval-epoch fix first.

# NEXT_ACTION — updated 2026-12-05 (daily routine, branch `routine/daily-2026-12-05`)

**What shipped:** open item 7 from 2026-12-04 fixed: the Telegram workflow Approve button (`wfo:approve:<run_id>`) no longer leaves "Approved" on screen when `approve_async` raises `ApprovalNotPersisted`; the message is corrected and the Approve/Reject buttons return (`telegram_bot._resume_approved_run`, `tests/test_telegram_wfo_approval_persist.py`).

## Open items (need the operator)

1. `GH_PAT` is fixed: the operator saved a new PAT in GitHub Actions and Render. It returned 401 up to the 07:28 UTC probe (run 47494221308), and a dry-run dispatch of `quick-note-claim-sweeper.yml` at 08:30 UTC (run 47499492429) authenticated and succeeded. The Quick Note, Autonomous Fix/Agent, Bounty Hunter and auto-merge workflows should recover on their next runs.
2. Render backend deploy is manual: dispatch `deploy-backend.yml` to ship merged backend changes.
3. Items 3, 4, 5, 6, 8, 9 from 2026-12-04 below are still open.
4. Pre-existing orchestrator race, found by CodeRabbit on #2080 and confirmed by trace: with two approvals of the same run in flight (two Telegram taps, or two HTTP approves), tap A's failed save makes `persist_approval` (`services/workflow_run_guards.py:53-54`) clear the approval fields that tap B set and saved. B's queued job then parks the run again (`workflow_orchestrator.py:901-902`), while the chat says "Approved". Proposed fix: an approval epoch on the run, so the rollback only undoes its own approval, or approvals serialised per run. Not done in #2080 (orchestrator zone, see bug log row 17).
# NEXT_ACTION — updated 2026-12-06 (branch `claude/loving-davinci-hhznf1`)

**What shipped:** #2086 (agent work recorded in the knowledge base, tabs fixed) is merged and deployed (`652918d` live). This branch makes the knowledge base readable by agents (`services/knowledge_base.py` recall next to agent memory), imports repo docs at startup and refreshes them on change, backfills finished tasks, and records the first entries in `.claude/state/learnings.md`.

## Open items

1. After this merges, dispatch `deploy-backend.yml`; then check the Render log for "Knowledge base seeded" and the Docs tab for the `repo-doc` pages.
2. SEO audit items saved before #2086 still have no `company_id` and stay off the Company Graph.
3. Sources are still added only by hand; nothing turns agent artifacts (PRs, files) into sources.

---
# NEXT_ACTION — updated 2026-12-06 (branch `claude/zealous-cori-287hoh`)

**What shipped (branch pushed, no PR yet):** ideas adapted from hyperagent-openai-gateway onto the proxy's `/v1` surface: the OpenAI error envelope on `/v1/*` HTTP and 422 errors (`detail` kept), CP1252/Latin-1 JSON body repair for Windows PowerShell 5, no backend connection detail in `/v1` 503s, and `tests/test_gateway_openai_compat.py` driving `/v1` with the official `openai` SDK (CI now installs `openai`). An independent verifier returned PASS. Full suite in the session container: 11746 passed, 0 failed, 7 errors that all need a local MongoDB.

## Open items

1. Open a PR from `claude/zealous-cori-287hoh` when the operator asks.
2. Not done: a native `/v1/responses` endpoint (stateless `previous_response_id` rebuild through ProviderManager). It is still a raw passthrough to Ollama, and it needs a store plus a new endpoint.
# NEXT_ACTION — updated 2026-12-05 (branch `claude/adoring-brown-t6xr47`)

**What shipped (not merged):** baseline governance denies now block in observe mode (`GOVERNANCE_BASELINE_ENFORCED`), MCP server refuses non-loopback callers (`MCP_LOOPBACK_ONLY`), loop registry cadence drift check + `autonomous-cycle` fixed to 96/day.

**Before deploying this branch:** delete `MCP_SERVER_BASE_URL` from the Render dashboard env for `local-llm-server` (or set it to `http://127.0.0.1:$PORT/mcp-internal`). Otherwise the agent loop's own MCP calls get 403. After deploy, check that an agent task runs `run_command` successfully.

# NEXT_ACTION — updated 2026-12-05 (branch `claude/loving-davinci-hhznf1`)

**What shipped:** knowledge base fix. Every task reaching `done` now writes a wiki page (`task-<task_id>`), an `agent_knowledge` activity entry and, for company tasks, a company knowledge item (`tasks/knowledge_capture.py`, hooked in `TaskStore.update`). `KnowledgeItem` gained `company_id`. Knowledge screen: New-doc modal, doc viewer, activity labels/filters and search fixed.

## Open items

1. Knowledge items written before this change (SEO audits) have no `company_id` and stay off the Company Graph; a backfill would need the audit's company, which the item never stored.
2. Backend deploy is manual: dispatch `deploy-backend.yml` after merge, or agents keep writing nothing in prod.
3. Sources are still only added by hand; nothing ingests agent artifacts (PRs, files) as sources.

---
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
# NEXT_ACTION — updated 2026-11-30 (daily routine)

**What shipped:** daily automation 2026-11-30 on branch `routine/daily-2026-11-30`:
1. `claude-haiku-5-5` and `claude-haiku-5-5-20261007` added to `anthropic` and `aerolink` routing candidates in `config/models.yaml` and `packages/ai/brain_config.py`.
2. `packages/ai/router.py` emergent-anthropic default updated from retired `claude-sonnet-4-5-20250929` to `claude-sonnet-5-5`.
3. `claude-sonnet-4-5` marked `deprecated: true`, `retire_on: 2026-11-30`, `successor: claude-sonnet-5-5` in `config/llm/models.yaml`.
4. 8 regression tests added in `tests/test_daily_automation_2026_11_30.py` — all pass.

## Open items

1. Previous daily run `routine/daily-2026-11-24` was never merged to master — today's branch contains the same changes (haiku-5-5, router default fix). After this PR merges, that branch can be closed.
2. Item 2 from 2026-11-16: pre-dispatch window guard in `router/` (rule 40 flag) — still unstarted.
3. Item 3 from 2026-11-16: JSON structured log mode — still unstarted.
# NEXT_ACTION — updated 2026-11-30 (daily routine, branch `routine/daily-2026-11-30`)

**What shipped:** backlog #2018 item 1: `ProviderRouter.chat_completion` runs in an `llm.chat` span with GenAI attributes (`packages/ai/llm_tracing.py`).

## Open items

1. Backlog #2018 items 2 to 4 not started (item 3 has a rule 40 flag).
2. Baseline: `tests/test_provider_chain_refresh.py::test_402_quarantines_the_provider_and_fails_over` fails on clean master under `-k "router or provider or failover"` (passes in isolation) — order-dependent, not investigated.

---
# NEXT_ACTION — updated 2026-11-14 (daily routine)

Backlog W46 items 2 and 3 were already on master (#1955, #1959); item 1 (per-role effort) is still open and is the next candidate. Shipped today: docs fix so `AGENT_PLANNER/EXECUTOR/VERIFIER_MODEL` defaults in `docs/configuration-reference.md` match `agent/loop.py` (the retired nemotron-3-super is no longer named as the default). Item 3 of the 2026-11-12 open list above is closed by this.
# NEXT_ACTION — updated 2026-11-16 (daily routine, branch `routine/daily-2026-11-16`)

**What shipped:** backlog #1980 item 1: `/v1/models` on the main proxy advertises an additive `context_window` for registry-known models (`proxy.py`, `_context_window_field`).

## Open items

1. Backlog items 2 (pre-dispatch window guard, rule 40 flag in `router/`) and 3 (JSON log mode) not started; item 2's "does the router already guard?" is still unverified.
2. Baseline: `tests/test_auth_me_regression.py` errors on clean master in this container (no MongoDB); CI is the gate.

---
# NEXT_ACTION — updated 2026-11-14 (enterprise reliability plan, branch `claude/enterprise-reliability-plan`)

**What shipped so far:** the plan, as draft PR #1965: `docs/plans/2026-11-14-enterprise-reliability-durable-execution-plan.md`. No code.

## Open items

1. Decisions D1 to D5 are made (plan section 4); implementation proceeds in the phases of plan section 2.2 on this branch.
2. Not run yet: frontend checks, anything against live Render. Rows marked "not verified" in the gap matrix are settled during phase 2.

---
# NEXT_ACTION — updated 2026-11-12 (retired-model auto-replacement, same branch)

**What shipped:** `packages/ai/model_retirement.py` + live control `MODEL_AUTO_HEAL_ENABLED`: stored model choices move off provider-retired ids for every provider, from 404/410 evidence plus the provider's `/models` listing. Two verifier rounds, both PASS+NOTES; deny-list and id-spelling notes fixed with tests.

## Open items

1. Strikes and replacements live in process memory; after a restart a retired id costs two failed calls (about 30 min apart) before it is replaced again. The brain config change is persisted.
2. A replacement is never undone automatically if the original id comes back.
3. `docs/configuration-reference.md` lines for `AGENT_PLANNER_MODEL` / `AGENT_EXECUTOR_MODEL` / `AGENT_VERIFIER_MODEL` still name the retired `nvidia/nemotron-3-super-120b-a12b` as the default.
4. Not verified here: frontend tests/build (no node_modules), anything needing MongoDB or a live provider.

---
# NEXT_ACTION — updated 2026-11-12 (task failure rate, branch `claude/epic-hopper-mwe63w`)

**What shipped (pushed, no PR yet):** `agent/capacity_backoff.py` — a rate-limited brain is waited out (20 s, 40 s) instead of retried after 0.5 s; planning retries a capacity failure twice. `tasks/service.py` `_is_transient_error` — 429/5xx/sandbox-provider errors re-queue instead of failing. Independent verifier: PASS+NOTES (notes on loose markers fixed with tests).

**Evidence (Render logs, 2026-11-12, via the Render connector):** tasks end in `All brain providers exhausted` / `nvidia HTTP 429`; Groq key quota exhausted; ~20 adaptive-halter trips in under 3 h, each three steps failing ~5 s apart.

## Open items

1. **Not shipped, needs a live probe:** `gpt-oss-20b` re-sends an identical prompt up to 4x per tool selection (reasoning-only replies, no JSON). Candidates: `reasoning_effort: low` for gpt-oss on NVIDIA/Groq, and `response_format: json_object` in `AgentRunner._chat_json`. Neither could be tested from the build container.
2. **Operator:** capacity is one free NVIDIA key. Add Cerebras/TokenIn keys or a second NVIDIA key; Freestyle allowance is used up (`429 LIMIT_EXCEEDED`), Daytona returns HTML errors, E2B auth returned 503.
3. Stored `nvidia-nim` provider record still defaults to retired `nvidia/nemotron-3-super-120b-a12b` (404 every 30 min); `frontend/src/pages/SetupWizardPage.js` and `frontend/src/v5/screens/ProvidersScreen.jsx` still offer it.
4. After deploy, re-check halter trips and `brain capacity error, waiting` log lines to confirm the effect.
5. Full suite cannot run here (no MongoDB); CI is the gate.

---
# NEXT_ACTION — 2026-11-11
# NEXT_ACTION — 2026-11-12

No pending action. #1923 (`f7b5bc83`), #1913 (`825f71ee`), the regenerated graph report (`262c591f`) and the DeepSeek rate decision are all on master, with no open follow-ups left from this session.

Next session: start from `openrouter.ai/models` for the daily catalogue pass. This file is a pointer — `update_next_action` replaces it wholesale, so durable items belong in `.claude/state/active-tasks.md`.
