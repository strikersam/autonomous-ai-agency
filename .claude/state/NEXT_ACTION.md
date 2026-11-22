# NEXT_ACTION — updated 2026-11-22 (daily automation)

**What shipped:** PR #2013 (`feat(models): add claude-haiku-5-5 to anthropic and aerolink provider candidates`).
- `claude-haiku-5-5` and `claude-haiku-5-5-20261007` wired into the `anthropic` and `aerolink` failover chains in `config/models.yaml`.
- Changelog gates green; Python test + security checks still running at session end.

## Open items

1. **PR #2013** — waiting for CI to complete (Python 3.13 tests, Playwright, security scans still in_progress). Merge when green.
2. **Active task 50** (central provider catalogue) — P1–P4 still pending; needs real pytest suite (no backend deps in this container).
3. **Active task 53** (Code Mode) — waiting for Render A/B verdict after deploy.
4. **Potential next daily item**: expose `supports_structured_output` and `supports_vision` in the `/v1/models` response, following the `context_window` addition in PR #1994. Research confirms OpenAI's Structured Outputs (`response_format: json_schema`) is a gap in the current proxy surface — scope a PR touching `proxy.py` only (rule 40: check if change stays under 5 files in that path).

---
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
# NEXT_ACTION — 2026-11-11
# NEXT_ACTION — 2026-11-12

No pending action. #1923 (`f7b5bc83`), #1913 (`825f71ee`), the regenerated graph report (`262c591f`) and the DeepSeek rate decision are all on master, with no open follow-ups left from this session.

Next session: start from `openrouter.ai/models` for the daily catalogue pass. This file is a pointer — `update_next_action` replaces it wholesale, so durable items belong in `.claude/state/active-tasks.md`.
