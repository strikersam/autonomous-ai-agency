# NEXT_ACTION — updated 2026-12-04 (daily routine)

**What shipped:** daily automation 2026-12-04 on branch `claude/intelligent-gates-f6451z`:
1. README `What's New` table updated with three features merged 2026-12-01 to 2026-12-04:
   - MCP workspace secret isolation (#2074)
   - Scheduled-task admin panel (#2072)
   - OpenTelemetry GenAI semantic-convention attributes (#2063)
2. `graphify-out/GRAPH_REPORT.md` refreshed.

**Research findings (no new model declarations needed):**
- No new Anthropic models in December 2026 (Claude Opus 5.6 forecast ~Dec 21, not released).
- NVIDIA Nemotron 3.5 Decision (8B agentic) previewed Dec 1; API not released yet.
- `meta-llama/llama-4-scout-17b-16e-instruct` on Groq is at `priority: 99` (explicit-only); research suggests possible shutdown but contradicts the 2026-10-04 addition date — needs live probe to confirm before retiring.

## Open items

1. **Groq llama-4-scout probe**: research says shut down July 17, but repo added it Oct 4 (contradiction). Confirm via live endpoint probe before retiring.
2. **NVIDIA Nemotron 3.5 Decision**: expected mid-December; add once API ID is confirmed.
3. **Claude Opus 5.6**: forecast ~Dec 21; add once released.
4. Backlog #2018 items 2–3 (rule 40 flag on item 3) not started.
5. Active task #54 (enterprise reliability) in progress on `claude/enterprise-reliability-plan`.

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
