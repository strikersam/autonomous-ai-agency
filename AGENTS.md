# AGENTS.md — Codebase Map & Operations Reference

> **The rules are in [`CLAUDE.md` §1](CLAUDE.md#1-the-rules).** All 44 of them, binding on
> every agent — Claude, Codex, Cursor, Aider, or anything else. Read that section before
> changing code.
>
> This file is reference: where things are, how big they are, how the system is deployed
> and monitored. It restates exactly one rule, rule 49 below, mirrored verbatim at the
> operator's request and kept identical by `scripts/check_verification_rule.py`. Any other
> restated rule is a bug: delete the copy — see `.claude/rules-archive/CONFLICTS.md` for what duplicated rule
> sets did to this repo.


## Verification rule (mirrored from CLAUDE.md §2, binding on every agent)

<!-- pstack-verification:start -->
49. **No "done" without an independent verifier (pstack).** Before any task is reported
    done, by a coding agent or by an agency agent, a verifier that did not write the
    change tries to break it. It exercises the real artifact (runs the feature, the
    tests, the built page; not "it compiles", not the author's own report) and returns
    `PASS`, `PASS+NOTES`, or `FAIL` with a report: what it checked, what it found broken,
    what was fixed, and the evidence (command output; screenshots for any UI change).
    `FAIL` sends the work back: fix every defect it found, then verify again, until it
    passes. Only `PASS` or `PASS+NOTES` permits a done claim, and the report quotes that
    verdict. Work in small units that each end in a check. Agency tasks enforce this in
    code (`tasks/verification.py`, live control `TASK_VERIFICATION_REQUIRED`). Source:
    pstack's `principle-prove-it-works` and its independent per-PR verdict
    (github.com/cursor/plugins/tree/main/pstack, github.com/michael-denyer/pstack-claude).
    This rule is mirrored byte-for-byte in every agent instruction file;
    `python scripts/check_verification_rule.py` fails if a copy drifts.
<!-- pstack-verification:end -->

---

## Architecture

```
Client: Claude Code / Cursor / Aider / Continue / Telegram / SPA
                          │  HTTP (OpenAI / Anthropic / Ollama format)
                    Bearer Auth / JWT
                          ▼
              proxy.py (FastAPI :8000)
              Auth → Rate Limit → Route
                          │
     ┌────────────────────┼────────────────────┐
 /v1/messages   /v1/chat/completions        /api/*
 Anthropic compat   OpenAI handlers      Ollama native
     └────────────────────┼────────────────────┘
                          ▼
                    router/ModelRouter
                    classify_task()
                          ▼
                       Ollama
                          ▲
                 agent/AgentRunner
                 Plan → Execute → Verify
```

`backend/server.py` (FastAPI :8001) is the second app: dashboard API, company graph,
onboarding, workflow orchestrator, secrets, skills.

---

## Codebase map

Line counts re-measured 2026-08-10 (`wc -l`). Re-run before trusting them — the previous
version of this table was off by up to 4,179 lines on a single file.

| Path | Purpose | Lines | Risk |
|------|---------|------:|------|
| `backend/server.py` | Dashboard API server | 10,666 | HIGH |
| `proxy.py` | Main entry point, auth, rate limit, routing | 4,116 | HIGH |
| `agent/loop.py` | AgentRunner — plan/execute/verify loop | 2,940 | **RISKY** |
| `packages/ai/router.py` | Multi-provider backend with fallback | 1,988 | Medium |
| `services/workflow_orchestrator.py` | Workflow execution engine | 1,940 | HIGH |
| `services/scanner.py` | Tech stack scanner (Playwright) | 1,726 | Medium |
| `services/company_graph_store.py` | Company knowledge graph persistence | 1,722 | Medium |
| `services/ceo_dispatcher.py` | CEO delegation + supervised escalation | 1,083 | HIGH |
| `packages/config/control_catalogue.py` | Declarative platform-control table | 1,064 | Low |
| `direct_chat.py` | Direct chat sessions, intent classification | 892 | Medium |
| `agent/repowise.py` | RepowiseIntelligence — codebase analysis | 867 | Low |
| `chat_handlers.py` | OpenAI/Ollama streaming handlers | 866 | Medium |
| `handlers/anthropic_compat.py` | Anthropic API adapter | 739 | Medium |
| `router/registry.py` | Model capability registry | 671 | Medium |
| `services/ceo_micromanager.py` | Tier ladder, decomposition, subtask briefs | 643 | Medium |
| `services/ceo_ledger.py` | Durable goal/subtask/attempt record | 616 | Medium |
| `router/model_router.py` | ModelRouter — central routing logic | 529 | HIGH |
| `services/ceo_supervisor.py` | 24x7 sweep: close / re-drive / abandon goals | 497 | HIGH |
| `agent/web_reach.py` | Zero-key read-only internet access | 460 | **RISKY** |
| `langfuse_obs.py` | Langfuse trace emission | 451 | Low |
| `packages/config/settings.py` | Central settings / env resolution | 415 | Medium |
| `packages/auth/rbac.py` | Role-based access control | 391 | **RISKY** |
| `key_store.py` | API key CRUD, SHA-256 hashing, persistence | 305 | **RISKY** |
| `services/ceo_quality.py` | Anti-slop gate + bounded escalation ladder | 222 | Medium |
| `agent/tools.py` | WorkspaceTools — filesystem read/write | 210 | **RISKY** |
| `handlers/v3_auth.py` | JWT validation | 177 | **RISKY** |
| `router/classifier.py` | Task classification | 172 | Medium |

### Risky modules

Rule 15 gates these behind the `risky-module-review` skill. The auth modules moved into
`packages/auth/` — the old top-level `admin_auth.py`, `rbac.py`, and `social_auth.py`
paths no longer exist, so any document still naming them is stale and the gate it
describes cannot fire.

| Module | Risk |
|--------|------|
| `packages/auth/admin.py` | Admin session auth, cookie signing |
| `packages/auth/rbac.py` | Permission enforcement |
| `packages/auth/oauth.py` | GitHub/Google OAuth flows |
| `packages/auth/service_token.py` | Service-token issuance and checks |
| `key_store.py` | API key storage, hash operations |
| `agent/tools.py` | Filesystem write surface |
| `agent/web_reach.py` | Outbound fetch surface — the SSRF boundary |
| `handlers/v3_auth.py` | JWT validation |
| `proxy.py` auth middleware | Request authentication |

### File-size exceptions

These files are past rule 28's 800-line limit with justification on record. Add to this
list rather than silently exceeding it.

**`packages/config/control_catalogue.py`** (1,064) is one flat declarative table — the
platform controls an operator can set from the dashboard — with no executable logic. The
types and builders live in `control_specs.py` and the lookup, grouping, and coercion API
in `control_registry.py`, both well inside the limit. Cutting the table at a group
boundary would not shrink any reader's working set, only make "where is control X
declared" a two-step question. Revisit if logic accumulates in the catalogue, which is
what the limit exists to catch.

**`services/ceo_dispatcher.py`** (1,083) is a pre-existing orchestration hub sitting on
the EXECUTE hot path, so splitting it is a standalone refactor rather than a rider on a
behaviour change. Decompose along the seam the CEO work already exposes: delegation and
planning, supervised execution, ledger writes. `services/ceo_micromanager.py` was split
at that seam — the judging half became `services/ceo_quality.py`.

**`packages/config/settings.py`** (878) was already past the limit on master (850) when
2026-11-27's `IMPROVEMENT_TEST_SCAN_ENABLED` control added one attribute and one property.
It is one `Settings` object of independent env-backed fields and properties; split it by
control group (as `control_catalogue.py` groups them) in a standalone refactor.

**`tasks/store.py`** (984; 956 on master, grew by `count_queued` for the board, 2026-12-31) and **`agent/skill_registry.py`** (864; 2026-12-19's fetch size caps added 11 lines of wiring, with the logic in `agent/skill_fetch_limits.py`) were both
already past the limit on master (833 and 839) when 2026-11-14's event-loop work touched
them; that work added a few lines each and moved no logic. Neither is a split worth
doing as a rider on a behaviour change. `tasks/store.py` divides along its query methods
(`list_*`, `get_due_soon`) versus its write path; `agent/skill_registry.py` along remote
fetching (`_fetch_*`) versus the pure text-analysis helpers (`_extract_*`, `_analyse_text`),
which need no registry state.

**`tasks/api.py`** (836) was already past the limit on master (832) when `queued` was added to the task totals (2026-12-31). It divides along its read routes (lists, totals) versus the routes that change a task.

**`packages/llm/router.py`** (1,268) and **`services/brain_failover.py`** (1,588) were already past the limit on master (1,246 and 1,539) when 2026-12-05's failover fixes added `_ready_first` and the timed auto-disable. The router divides along candidate building (`_candidates`, `_models_for`, `_limit`, `_ready_first`) versus dispatch; `brain_failover.py` along its kill-switch store versus the legacy `FailoverManager`. Both are standalone refactors, not riders on a production fix.

**`services/e2b_sandbox.py`** (820) was at 815 when 2026-12-13's leak tracing added five lines to `open`/`close`; the tracker itself lives in `services/sandbox_leak_trace.py`. The file divides along the session lifecycle versus the per-tool handlers (`_write_file` … `_git_diff`). **`services/brain_failover.py`** (1,630) grew by the operator-brain hook in `_build_registry`; the lookup lives in `services/operator_brain_provider.py`, and the provider spec table is the natural first split.

**`chat_handlers.py`** (1,025; 998 on master) was past the limit already. It grew on 2026-12-31 by recording abandoned streams; the shared part is in `packages/gateway/context.py`. The Ollama and OpenAI handlers are the natural split.

**`agent/agency.py`** (1,255; 1,225 before) was past the limit already. It grew on 2026-12-31 by `_issue_directive` and the CEO's supervision duty (`agent/ceo_supervision.py`); the rules for issue pieces and open pull requests are in `tasks/issue_units.py` and `tasks/pr_backlog.py`. The CEO prompt helpers at its end are the natural first split.

**`packages/ai/cost_tracker.py`** (811), **`runtimes/adapters/internal_agent.py`** (892) and **`packages/ai/failover_client.py`** (1,101; 1,086 on master; grew by the router bypass for a live home PC, 2026-12-13, and its longer call timeout, 2026-12-14) were at or past the limit on master (800, 801 and 1,035) when 2026-12-13's Altare provider and sandbox-cleanup fixes touched them. `cost_tracker.py` grew by Altare's five prices; its price table belongs in its own module, but about 35 tests read `cost_tracker.py` by path for model ids, so the split is a standalone refactor that moves those tests with it. `internal_agent.py` grew because cancellation cleanup now covers sandbox seeding, extraction and a close interrupted mid-kill; the next split is the provider-header and E2B wiring out of `execute`. It grew again on 2026-12-24 by the handling of a lost sandbox at each stage of a run (what the run returns then is in `runtimes/sandbox_wait.py`). Both grew on 2026-12-31 by usage recording (`cost_tracker.py` to 852: native Anthropic counts; `failover_client.py`: one hook per successful call); the stored rows live in `packages/ai/usage_ledger.py`. `failover_client.py` gained the model-scoped `403 model_not_allowed` branch; it divides along response classification versus the chain walk. **`services/workflow_orchestrator.py`** (2,105; 2,083 on master) grew by 2026-12-19's operator resume (a thin `resume_failed`, and the queueing it shares with `approve_async` moved into `_enqueue_resume`; the rules and route are in `services/workflow_resume.py` and `backend/workflow_resume_router.py`), and earlier (2,048 → 2,081) by the operator-brain step in `resolve_provider_for` and the `_phase_timeout()` and `_probe_operator_brain()` helpers (2026-12-13); `resolve_provider_for` and the provider-policy helpers it imports from `backend.server` are the natural first split.

**`packages/ai/brain_config.py`** (1,823; 1,816 before) gained `set_brain_config`'s `skip_if` guard on 2026-12-20, so the brain watchdog re-checks an operator's save under the store lock. The file divides along the `BrainConfig` model and validators versus `BrainConfigStore` persistence. The same change (PR #2172) grew **`services/workflow_orchestrator.py`** to 2,203 (2,123 on master) by `_endpoint_for_saved_provider` and `_saved_provider_endpoint`, which serve the saved Brain model from its provider's record. Its natural first split is unchanged. It grew again on 2026-12-25 to 2,236 (2,223 on master) by a thin `reject`; the rules are in `services/workflow_run_guards.py`. The Telegram side of that fix took **`telegram_bot.py`** to 2,108 (2,069 on master); its workflow-approval callbacks (`_WfoMessageState` to `_process_wfo_callback`) are the natural first split.

**`packages/scheduler/scheduler.py`** (1,067; 1,027 on master) and **`tasks/api.py`** (877; 873 on master) were past the limit when 2027-01-01's separate worker touched them; the new code is in `packages/scheduler/sync.py` and `services/web_companion.py`, and only the hooks it needs were added. The scheduler's cleanup methods are its natural split.

`backend/server.py` and `proxy.py` are also over the limit and are being migrated per
`REWRITE_PLAN.md`. Neither is licence to add more.

**`agent/loop.py`** (4,260) is the pre-existing `AgentRunner` plan/execute/verify loop,
a risky module (`agent/CLAUDE.md`). The durable side effect recording of the 2026-11
reliability plan added a small net delta to `_auto_push_and_pr` and keeps its logic
in `packages/runs/side_effects.py`. How a step reads, names and rewrites files lives in
`agent/step_files.py`. Splitting the runner is a standalone refactor; new
logic belongs in helper modules, not here.

---

## Deployment

| Service | Platform | Trigger |
|---------|----------|---------|
| Proxy + Backend | Altare (deploys by itself; `deploy-backend.yml` checks it) | Push to `master` |
| Frontend SPA | **GitHub Pages** (`deploy-frontend.yml`, `actions/deploy-pages`) | Push to `master` |
| Remote Admin / Worker | Cloudflare Workers (`deploy-cloudflare.yml`) | Push to `master` |

There is no Vercel deployment. Earlier versions of this file said there was; no workflow
has ever referenced it (`grep -rli vercel .github/workflows/` returns nothing).

Local development:

```bash
source .venv/bin/activate
uvicorn proxy:app --reload --port 8000            # AI proxy
uvicorn backend.server:app --reload --port 8001   # dashboard API
```

### Release

1. Move `## [Unreleased]` to `## [vX.Y.Z] — YYYY-MM-DD` in both changelogs.
2. `pytest` green.
3. `git tag vX.Y.Z && git push origin vX.Y.Z`.
4. CI runs on the tag; deployment follows.

Full checklist: `docs/runbooks/release.md`. Run the `release-readiness` skill first.

---

## Monitoring

| Endpoint | Auth | Purpose |
|----------|------|---------|
| `GET /health` | None | Process liveness |
| `GET /api/doctor/public` | None | System-level checks |
| `GET /api/doctor/diagnostics` | JWT | Authenticated diagnostics |
| `GET /api/ping` | JWT | Backend liveness |
| `GET /api/status` | JWT | System status summary |

LLM traces go to Langfuse (`LANGFUSE_PUBLIC_KEY` + `LANGFUSE_SECRET_KEY`), errors to
Sentry when `SENTRY_DSN` is set, and verbosity is controlled by `LOG_LEVEL`.

Conditions worth an alert: 5xx rate above 1% over 5 minutes; Ollama health failing for
more than 60 seconds; an agent session with no progress for 10 minutes; rate-limit
buckets above 80% of capacity; memory above 85%.

---

## Agent roles

`agents/` holds 24 specialist profiles. The six with matching slash commands in
`.claude/commands/`:

| Agent | Scope | Skills it leans on |
|-------|-------|--------------------|
| Security | Vulnerability scanning, auth review, CVE monitoring | `risky-module-review`, `security-review`, `dependency-audit` |
| QA | Test coverage, regression detection, CI monitoring | `test-first-executor`, `council-review` |
| Architecture | Module boundaries, technical debt, ADRs | `implementation-planner`, `modularity-review` |
| DevOps | CI/CD, Docker, Render/Cloudflare deploys | `release-readiness`, `docs-sync` |
| Documentation | README, changelogs, API docs, runbooks | `docs-sync`, `changelog-enforcer` |
| Bug Fix | Reproduce, isolate, fix, test, PR | `test-first-executor`, `risky-module-review` |

---

## Claude Code subagents (cost-aware routing)

`.claude/agents/*.md` files with **YAML frontmatter** (`name`, `description`,
`tools`, `model`) are Claude Code project subagents — orchestrated by a human's
Claude Code session, not by the product runtime. Do not confuse them with two
neighbours: `agents/` above holds the 24 product specialist profiles, and the
**frontmatter-less** files in this same directory (`planner.md`, `implementer.md`,
`reviewer.md`, `judge.md`) are documentation of the internal
`nvidia`-model plan→execute→verify loop, which Claude Code ignores because they
carry no frontmatter.

The routing principle: **use the smallest model that reliably passes the task's
own evaluation.** Optimise for cost per *accepted* task, not raw token cost — a
cheaper model whose work is reworked costs more. Model tiers map to task shape:

| Subagent | Model | Tools | Why this tier |
|----------|-------|-------|---------------|
| `docs-auditor` | haiku | Read, Grep, Glob | Bounded, read-only doc accuracy review |
| `codebase-explorer` | haiku | Read, Grep, Glob | Read-only discovery; explicitly overrides the built-in Explore model choice |
| `feature-implementer` | sonnet | Read, Edit, Write, Bash, Grep, Glob | Routine scoped implementation with clear acceptance criteria |
| `verification-reviewer` | sonnet | Read, Grep, Glob, Bash | Independent, evidence-based correctness check; runs the tests itself (rule 46) |
| `risk-reviewer` | opus | Read, Grep, Glob | Independent ship / no-ship judgment over security, privacy, migration, rollback |

Discipline for the orchestrating session (the parent task is the contract):

- **Investigate before implementing.** Use `docs-auditor` / `codebase-explorer`
  first; call `feature-implementer` only once the plan and acceptance criteria are
  clear. Do not widen its write scope because a task "sounds small".
- **Separate implementation from review.** After implementation, run the two
  reviews independently and read-only. Never have multiple agents implement the
  same feature — that multiplies cost and merge work. Parallelism is for genuinely
  independent research or review.
- **Reserve Opus** for difficult architecture, ambiguous failure analysis, or
  high-risk changes where the added capability is justified by evidence — not by
  default, and not the reverse (Haiku is not the default just because it is cheaper).
- **Verify on evidence, not confidence** (rules 45-47). The human owns
  consequential decisions, approvals, and final ownership (rule 40).

Whether the routing actually pays off is a measured question, not an assumed one.
The harness for it is `evals/cost_aware_routing/` (`make eval-routing`, or
`python -m evals.cost_aware_routing --example`): a fixed task catalogue and a
**cost-per-accepted-task** score in which rework and rejected work count against
a cheap model. It ships the instrument, not results — record real runs per its
README and score them; do not quote the illustrative sample as a finding.

---

## Session state

Rules 43 and 44 govern what may be written where. The files:

| File | Content |
|------|---------|
| `.claude/state/active-tasks.md` | Live task tracker — injected at session start |
| `.claude/state/NEXT_ACTION.md` | Next step, read by `scripts/ai_runner.py` |
| `.claude/state/agent-state.json` | Machine-readable session state |
| `.claude/state/checkpoint.jsonl` | Ordered step log |
| `.claude/state/learnings.md` | Append-only session learnings |
| `.claude/state/runner.lock` | Active session lock |
| `.claude/state/archive/` | Completed task rows, moved out of the live tracker |

The parent directory is tracked in git and team-shared. `.claude/state/sessions/<id>/` is
gitignored and is the only place session-private material — anything that may contain the
operator's literal credentials — may go. The convention is documented in
`harness/skills/CATALOG.md`, and the redaction discipline in the `replay-learnings` skill.

---

## Git hooks

`git config core.hooksPath .claude/hooks` activates four blocking hooks. They enforce
mechanically what would otherwise have to be prose:

| Hook | Blocks on |
|------|-----------|
| `pre-commit` | Staged `.env` or `keys.json`; hardcoded `SECRET_KEY`; Python syntax errors |
| `commit-msg` | Code changes with no `docs/changelog.md` entry, unless the subject carries an exempt prefix |
| `pre-push` | `pytest -x` failing |
| `post-commit` | (non-blocking) refreshes the graphify knowledge graph |

`.claude/settings.json` adds two SessionStart hooks — `graphify-refresh` and
`session-plan-bootstrap` — plus a Stop hook that refreshes the graph in the background.

---

## Further reading

| Topic | Location |
|-------|----------|
| **The rules** | `CLAUDE.md` §1 |
| Naming, log levels, fixtures, performance targets | `ENGINEERING_STANDARDS.md` |
| Architecture overview | `docs/architecture/overview.md`, `ARCHITECTURE.md` |
| Model routing | `router/CLAUDE.md` |
| Agent orchestration | `docs/architecture/agent-orchestration.md`, `agent/CLAUDE.md` |
| Configuration | `docs/configuration-reference.md` |
| Runbooks, ADRs, changelog | `docs/` |
| Rules audit — what was cut and why | `.claude/rules-archive/` |
| Repo layout: what lives where, and the ICM restructure plan | `docs/plans/2026-12-05-icm-restructure-proposal.md` |
| Restructuring a folder or client repo for agents (ICM method) | `harness/skills/icm-architect/SKILL.md` |
| Product requirements (PRD) | `docs/product/PRD.md` |
| Generated media and published proof | `artifacts/brag/`, `proof/` |
