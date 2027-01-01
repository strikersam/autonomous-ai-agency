# API Surfaces and Route Map

This file is the technical companion to the README.
If you want the human-friendly product story, start with [../README.md](../README.md).

---

## Main proxy (`proxy.py`)

### OpenAI-compatible
- `POST /v1/chat/completions`
- `GET /v1/models` (entries carry an additive `context_window` when the router registry knows the model)
- `POST /v1/messages` (Anthropic-compatible messages)
- passthrough support for additional `/v1/*` routes
- errors on `/v1/*` use the OpenAI envelope `{"error": {"message", "type", "param", "code"}}` and keep `detail` alongside it
- JSON bodies that are not valid UTF-8 (Windows PowerShell 5 sends CP1252) are re-decoded and forwarded as UTF-8

### Ollama-compatible
- `/api/*` passthrough for Ollama-native routes such as chat and generate

### AI gateway (`packages/gateway/api.py`)
- `GET /gateway/metrics` — Prometheus text (`text/plain; version=0.0.4`) of per-request proxy usage: provider, model, prompt/completion tokens, latency, cost and outcome (`ok`, `error`, `cache_hit`, or `abandoned` for a stream the client closed early), labelled per consumer (capped at 50 values, then `other`). Requires an API key (`Authorization: Bearer` or `x-api-key`); `401` without one. Returns `404` unless `GATEWAY_USAGE_METRICS_ENABLED` is on. See [configuration-reference.md](configuration-reference.md#ai-gateway-hardening).

### Built-in admin and web UI
- `/admin/ui/*`
- `/admin/api/*`
- `/app`
- `/admin/app`
- `/ui/api/*`

### Agent and workflow surfaces
- `/agent/*` — agent sessions, memory, budgets, browser, voice, schedules, playbooks, terminal, skills, commits, scaffolding
- `/v2/agent/coordinate` — multi-agent coordination
- `/workflow/*` — CRISPY workflow engine

### Control-plane style routers mounted in the proxy
- `/api/auth/*`
- `/api/social/*`
- `/api/chat/*`
- `/api/models/*`
- `/api/providers/*`
- `/api/stats`
- `/api/activity`
- `/api/hardware/*`
- `/api/secrets/*`
- `/api/setup/*`
- `/api/observability/*`
- `/api/github/*`
- `/api/sync/*`
- `/api/tasks/*` — `GET /api/tasks/counts` returns `{counts: {<status>: n}, awaiting_approval: {<status>: n}, queued: n, agency_reviews: n}` (`agency_reviews` is how many `in_review` tasks the agency decides about itself; the second counts gated tasks, uncapped; `queued` is how many `in_progress` tasks still wait for an agent, without those counted at the gate) over the same set `GET /api/tasks/` lists: every owner for admins, the caller's own plus system tasks otherwise. The list is paginated (`limit` ≤ 200), so the board badges and the dashboard donut read their totals here. Tasks with the status `in_review` carry `review_by`: `agency` when the review autopilot decides and nobody has to approve, else `person`. Tasks at the gate before a run carry `approval_by` with the same two values in `GET /api/tasks/awaiting-approval` and `GET /api/tasks/{task_id}`. `POST /api/tasks/` accepts optional `goal` and `parent_task_id`. The parent must be a task the caller can open (404 otherwise), and the child inherits its `goal_chain`, which the runtime prompt shows as "Why this task exists".
- `POST /api/tasks/retry-failed` — authenticated. Re-queues every `failed` task in the caller's scope (a non-admin: their own and system-owned tasks; an admin: every owner's) back to `todo`, resetting each retry budget; the dispatcher still runs them one slot at a time. Returns `{retried, scanned}`, plus `truncated: true` when the 10,000-task batch limit was hit (call again to continue). `POST /api/tasks/retry-blocked` is the same for `blocked` tasks. The task board shows a "Retry all failed (N)" button when any task has failed.
- `POST /api/tasks/{task_id}/verification` — authenticated (task owner or admin). Records an independent verdict on a task (rule 49). Body: `{verdict: "PASS"|"PASS+NOTES"|"FAIL", checked: [str], defects_found: [str], fixed: [str], evidence: [str], notes: str}`; the caller is recorded as the verifier. A passing verdict on a task in `in_review` (or `needs_clarification`) marks it `done`; `FAIL` on a task in `in_review` or `done` re-opens it as `in_progress` and re-queues it. Returns `{task, requeued}`. Every task document now carries an optional `verification` report; while `TASK_VERIFICATION_REQUIRED` is on, an agent or runtime can only move a task to `done` when that report holds `PASS`/`PASS+NOTES` (otherwise it lands in `in_review`), and a person moving a task to `done` is recorded as the verifier. Evidence lines citing a screenshot (`screenshot:<id> <url>`) are kept only when that screenshot is already cited by this task's report.
- `POST /api/tasks/{task_id}/approve-execution` — authenticated (task owner or admin). Decides the approval a `requires_approval` task needs before it runs. Body: `{approve: bool, reason?: str, guidance?: str}`. `guidance` is added to the task as a comment before an approved run starts, so the agent reads it; rejecting moves the task to `wont_do` and logs `reason`.
- `GET /api/tasks/{task_id}/screenshots/{shot_id}` — authenticated (task owner or admin). Returns the JPEG an agent captured of a page it changed, as `image/jpeg` with `Cache-Control: private, no-store`. Only ids cited by the task's current verification report are served; anything else is 404.
- `/api/agents/*`
- `GET /api/home/summary` — authenticated. Finished tasks per day (14 days), the newest results with their pull request, and the problems the agency found itself (30 days). An admin sees all tasks, others their own and the agency's. Kept for 20 seconds.
- `GET /api/company/{company_id}/market` — authenticated, company access. The latest news briefing: `points` (each with the article it rests on), `news`, `updated_at`, `suggested_at`, `problem`, `running`.
- `POST /api/company/{company_id}/market/refresh` — authenticated, company access. Renews competitors, keywords, news and briefing in the background (202); 429 within five minutes of the last one, 409 when web access is switched off.
- `GET /api/agile/sprints` — authenticated. Every sprint with `metrics`, and since 2026-12-31 `automatic` (planned by the agency), `standup` (notes on a running sprint) and `review` (`went_well`, `went_poorly`, `action_items` of a closed one). Only an admin gets the parts that quote task titles: for others `standup` and `review` are empty, and so is the `goal` of an automatic sprint. Creating, starting and completing a sprint needs an admin.
- `GET /api/company/{company_id}/specialists` — authenticated, company access. `last_activity`, `success_count` and `status` come from the tasks each specialist worked on.
- `GET /api/agents/{agent_id}/memory` — authenticated (agent owner or admin, even for a public agent; `role:<role>` keys of the CEO dispatcher's specialists are admin-only, 404 otherwise). Returns `{memory_key, notes, episodes, undreamed_episodes}`: every note (kind, text, evidence, `status` unverified/verified/refuted, `layer` index/store, access count) and the 20 most recent episodes. Runs of a public agent by other users, and CEO role memory for a user's directives (`role:<role>|<user>`), are kept in separate per-user memories that this endpoint does not serve yet.
- `POST /api/agents/{agent_id}/memory/dream` — same auth. Runs one dreaming pass now and returns `{memory_key, status, details}` (`status` is `dreamed`, `nothing_new` or `no_usable_reply`); 502 when no model answered.
- `DELETE /api/agents/{agent_id}/memory/{note_id}` — same auth. Forgets one note; 204, or 404 if there is no such note.
- `/api/schedules/*`
- `/api/routing/*`
- `/runtimes/*`

---

## Separate hosted dashboard backend (`backend/server.py`)

The `backend/` app powers the separate React control plane and includes routes for:

- auth and social login
- chat sessions
- wiki pages and linting
- source ingestion: a source that summarises successfully also becomes a wiki page (`source-<id>`, tag `source`) that task recall reads, and deleting the source deletes that page; repo docs seeded at startup are listed as `repo` sources linked to their page (`wiki_slug`)
- knowledge map: `GET /api/knowledge/graph` (authenticated; `401` otherwise) returns `{nodes, edges, counts}` for the 150 most recently updated wiki pages: one node per page (`doc`, `task` or `source`, with its `slug`), an `agent` hub per agent that wrote pages, a `tag` hub per topic shared by two or more pages, and a `root`. Implemented in `services/knowledge_graph.py`
- providers and models
- API key management
- observability summaries and metrics (`/api/observability/metrics` returns the last 24 hours of stored model calls: requests, tokens, `total_spend_usd` (estimated spend), `total_savings_usd` (commercial price avoided) and a `by_tag` split)
- platform info and activity
- GitHub repo, branch, file, and PR flows
- GitHub repo-connect OAuth: `POST /api/github/oauth/start` (authenticated) returns the authorize URL; `GET /api/github/oauth/callback` no longer stores the token itself but hands the completing browser a one-time `claim_code` (popup `postMessage`, or `?github_claim=` in redirect mode); `POST /api/github/oauth/claim` `{claim_code}` (authenticated) binds the token only when the caller is the account that started the flow (`403` otherwise, `404` unknown or used code, 10-minute expiry)
- schedules and legacy scheduler compatibility routes
- governance: posture, policy, approvals, audit, sandboxes, and session budgets (`/api/governance/*`, admin-only)
- agent token usage per user for the current UTC day: `GET /api/usage/agent-tokens` (the caller's own usage; `401` unauthenticated) and `GET /api/admin/usage/agent-tokens` (every user, highest first; admin only, `403` otherwise). Both return `daily_cap` (`AGENT_USER_TOKENS_PER_DAY`, `0` = off), `tokens_used`, `remaining` (`null` when off) and `exceeded`. Counts are in-memory per process. Implemented in `backend/usage_router.py`
- Code Mode measurement (phase 2): `GET /api/admin/agent/code-mode/metrics` (admin only, `403` otherwise). Compares agent steps that had `run_code` (arm `on`) with the `AGENT_CODE_MODE_HOLDOUT_PERCENT` holdout: per arm `steps`, `llm_calls_mean`/`median` (tool-selection calls), `prompt_tokens_est_mean` (chars/4), `wall_s_mean`, `success_rate`, `selection_error_rate`; plus `run_code` program `ok_rate`, `inner_calls_per_program` and `errors_by_kind`, `delta_on_vs_holdout`, `enough_data` (≥30 steps per arm) and a `verdict` once there is enough data. Samples are numbers only, kept in memory and in `code_mode_samples` (30-day TTL). Implemented in `backend/code_mode_router.py` and `agent/code_mode_metrics.py`.
- Daily digest: `POST /api/admin/digest/send` (sends the report to Telegram; `503` when Telegram is not set up or refuses it) and `GET /api/admin/digest/preview` (returns the text, sends nothing). Both need the `X-Admin-Secret` header to match `DIGEST_SECRET` (or `ADMIN_SECRET`), and answer `401` when neither is set. Called daily by `.github/workflows/daily-digest.yml`. Implemented in `backend/admin_digest_router.py`.
- MCP workspace server: `POST /mcp-internal/mcp` on the backend (and `POST /mcp` in the standalone `mcp_server` container). Bearer `MCP_SECRET_TOKEN`; `401` otherwise, and every call is refused when the token is unset. JSON-RPC 2.0: `initialize`, `tools/list`, `tools/call` (workspace and git tools, governed), plus the read-only MCP Skills extension (`io.modelcontextprotocol/skills`): `skills/list`, `skills/get`, `resources/list` and `resources/read` serve every `harness/skills/<name>/` folder as `skill://<name>/<file>`, with a SHA-256 digest and size per file. Only indexed files are readable; hidden files and symlinks are never served. Implemented in `mcp_server/server.py` and `mcp_server/skills.py`.
- Code Mode MCP server (phase 7): `POST /api/code-mode/mcp` (authenticated; `401` otherwise, `404` when `CODE_MODE_MCP_SERVER_ENABLED=false`). JSON-RPC 2.0 MCP endpoint (`initialize`, `tools/list`, `tools/call`) with two tools: `search(code)` runs a Python-subset program over `agency.spec()` (a compact list of the agency's OpenAPI operations: path, method, summary, parameters); `execute(code)` can also call `agency.request('GET', '/api/...', query={...})`, made in-process with the caller's own `Authorization`/`Cookie` headers. GET only, only paths the spec declares, never this endpoint; results capped at ~6,000 tokens. Implemented in `backend/code_mode_mcp_router.py`.
- Telegram bot control-plane (`/api/telegram/*`)

### Cost and metrics (`/api/metrics/*`, authenticated)
- `GET /api/metrics/cost-attribution` — per-model token usage and estimated USD spend, plus a per-task-tag breakdown and totals. In-memory, resets on restart.
  - Optional `group_by=model|tag` adds `group_by` and a `groups` list sorted by spend. Omitted, the response is unchanged.
  - `group_by=provider` returns `400`: a model's entry keeps the providers that served it as a set, so its spend cannot be split between them.
  - There is no time-window parameter: the aggregates keep no timestamps.
  - Optional `label=<label>` narrows the snapshot (`models`, `by_tag`, `totals`) to calls recorded under that attribution label and adds `label`; it combines with `group_by`. An unknown label returns empty aggregates. Once any labelled call exists, the unfiltered response also carries a `by_label` rollup; with no labelled calls (`COST_ATTRIBUTION_LABEL` unset and no caller label) it is unchanged.
- `GET /api/metrics/cost-table` — the active per-model price table, useful for confirming `MODEL_COST_INPUT` / `MODEL_COST_OUTPUT` overrides.
- `DELETE /api/metrics/cost-attribution` — admin-only reset of the counters.

### Network doctor (`/api/doctor/network`, `backend/doctor_network.py`, authenticated)

- `GET /api/doctor/network`: connectivity only. Probes each provider in the failover chain
  (`ProviderRouter.from_env()`) with the router's own `health_check`, concurrently, each probe
  capped at 12 s. It returns `ready` (at least one provider reachable), `reachable`, `total`, and
  per provider `provider_id`, `type`, `priority`, `reachable` and `latency_ms`, with no base URLs
  or keys. It runs none of the storage, GitHub or agency checks of `/api/doctor`.

### Health (`backend/server.py`, public)

- `GET /api/health`: public; also says in `self_merge` whether verified pull requests may merge themselves right now (`AGENCY_FULL_AUTONOMY` on and the kill switch off), and in `deploys_when_quiet` whether the app deploys merges itself once no task runs.

### Altare platform view (`/api/altare/*`, `backend/altare_router.py`, admin, read-only)

- `GET /api/altare/health`: whether the agency can reach Altare over MCP, and how many tools it may use.
- `GET /api/altare/ops/status`: counters of the deploy monitor.
- `GET /api/altare/ops/scan`: failed or stalled deploys right now; files nothing. See [altare-mcp.md](altare-mcp.md).

### Live doctor (`/api/doctor/live`, `backend/doctor_live.py`, admin)

- `POST /api/doctor/live`: sends one tiny real completion to every brain provider whose key is
  set or that is in the failover chain (`services/brain_failover`), using the BrainCard liveness
  probe, at most 12 at a time. Admin-only because each run spends tokens. Returns `ready` (a
  provider in the chain answered), `ok`, `probed`, `in_chain`, `run_at`, and per provider
  `provider_id`, `name`, `tier`, `model`, `key_present`, `in_chain`, `verdict` (`ok`,
  `rate_limited`, `out_of_credit`, `key_rejected`, `model_missing`, `timed_out`, `failed`,
  `policy_blocked`, `not_configured`), `status_code`, `latency_ms` and `detail`. `detail` quotes the
  provider's own error sentence with keys, long ids, addresses, URLs and e-mail addresses removed
  (`services/provider_error.py`); no keys, base URLs or raw error bodies. A provider has 30 seconds
  to answer. A provider the inference
  privacy mode (`packages/ai/inference_policy.py`) forbids is reported `policy_blocked` and never sent a
  request; an off-chain provider is probed at its configured base URL.

### Provider keys (`/api/brain/provider-keys`, `backend/provider_keys.py`, authenticated)

- `GET /api/brain/provider-keys`: `paid_allowed` (`ALLOW_PAID_BRAIN` or the Providers
  screen's paid toggle) and, for every brain provider in the failover registry, `id`, `tier`,
  `key_present` and `in_chain`. Booleans only: no key, key name or base URL. The Providers
  screen uses it to show "Key set · paid off" for a paid provider whose key is set while paid
  access is off.

### Workflow run resume (`/api/workflow/orchestrator/runs/{run_id}/resume`, `backend/workflow_resume_router.py`, authenticated)

- `POST /api/workflow/orchestrator/runs/{run_id}/resume` — resume a `failed` or `cancelled` golden-path run from its first phase without output; finished phases are not re-run. Owner or admin only; another user's run reads as 404. `202` when queued (`200` if it ran inline), `404` for an unknown run, `409` when the run is not resumable (any other status, no stored request, or every phase finished and verification failed). A run whose plan was never approved returns to the approval gate. The kill switch and per-user quota apply. Restart recovery still never revives a failed run on its own.

### SAM (`/agent/sam/*`, authenticated)

- `GET /agent/sam/status` — SAM session count and uptime
- `POST /agent/sam/chat` — talk to SAM. Optional `screen` (`hub` or `hub/tab`, e.g. `work/roadmap`) tells SAM what the Commander is looking at. The session is namespaced per caller. For admins, free text is routed to one of SAM's catalogue actions (`agent/sam_tools.py`); the response's `needs_confirmation` is `true` while a safety change waits for the Commander to reply "confirm" (2-minute window). Admins can delegate ("create a task to …"), run CEO triage ("triage the queue") and get a live brief ("brief me"); non-admins can chat and read/fix alerts
- `POST /agent/sam/speak` — synthesise a reply as audio
- `GET /agent/sam/avatar` — `{enabled, can_orchestrate}`: whether to show the floating SAM avatar to this caller (`SAM_AVATAR_ENABLED` / `SAM_AVATAR_SCOPE`)
- `GET /agent/sam/livekit/status`, `POST /agent/sam/livekit/token` — realtime voice transport. The token carries a signed `{"role": "admin"|"user"}` metadata claim; the voice worker's `create_task` tool is admin-only and uses the same fail-closed approval gate as chat

### Telegram (`/api/telegram/*`)

- `GET  /api/telegram/diag` — unauthenticated diagnostic snapshot (bot token masked). Reports config (`run_telegram_bot`, `poller_disabled`, allow/admin IDs) **and live state**: `poller_last_poll_age_sec` / `poller_running_here` (is the getUpdates consumer draining updates in this process?) and `webhook` (`has_webhook`, `pending_update_count`, `last_error_message`). Use it when cards arrive but inline buttons do nothing.
- `POST /api/telegram/webhook` — inbound Telegram webhook (the non-polling delivery path). Authenticated by the `X-Telegram-Bot-Api-Secret-Token` header matched against `TELEGRAM_WEBHOOK_SECRET` (mismatch/unset → 403); no JWT. Active only when `TELEGRAM_WEBHOOK_ENABLED=true` + secret set, in which case startup registers the webhook and the getUpdates poller is not started. Dispatches to the same callback/message handlers as polling.

### Governance (`/api/governance/*`, admin-only)

Read and operate the governance layer. Every route requires an authenticated
admin. Policy authoring is propose-only — the live policy file is never written
over HTTP; a proposed change opens a pull request, which needs green CI and an independent verifier's pass to merge itself (a person can merge with green CI alone unless `Verifier verdict` is a required status check).

- `GET  /api/governance/status` — mode, policy source/version, sandbox posture
- `GET  /api/governance/policy` — the effective (compiled) policy document
- `GET  /api/governance/policy/raw` — the raw `config/agent_policy.yaml` text (for the editor)
- `POST /api/governance/policy/reload` — re-read the policy file
- `POST /api/governance/policy/simulate` — dry-run a decision, no action taken
- `POST /api/governance/policy/validate` — validate a proposed policy + return a diff
- `POST /api/governance/policy/propose` — open a PR carrying a proposed policy (requires `GH_PAT`)
- `GET  /api/governance/audit` — recent audit events, filterable
- `GET  /api/governance/metrics` — counters for dashboards/Prometheus
- `GET/POST /api/governance/approvals[...]` — pending approvals and approve/deny. `POST .../approvals/{id}/approve` takes an optional body `{"note": str, "scope": "once"|"action"|"session"}` (default `once`; no body keeps the old behaviour). A wider scope also issues a time-limited session grant so the same agent session is not asked again; the response carries a `grant` object (or `null`). Grants never cover the `credential` surface, anonymous sessions, or DENY verdicts, and are off when `GOVERNANCE_SESSION_GRANTS_ENABLED=false`
- `GET /api/governance/grants` — active session approval grants (admin)
- `DELETE /api/governance/grants/{grant_id}` — revoke a grant (admin)
- `GET/POST/DELETE /api/governance/sandboxes[...]` — live sandboxes, reap, destroy
- `GET  /api/governance/budget[/{session_id}]` — live per-session budgets

### Paid audits (`/api/audit-orders`, `backend/audit_orders_router.py`, admin-only)

The website-audit checkout, in test mode: PayPal's sandbox or a simulated payment. There is
no public checkout. Orders and reports are stored (`services/audit_orders.py`).

- `GET  /api/audit-orders` — whether payments are on (`AUDIT_PAYMENTS_ENABLED`), price, whether the PayPal sandbox is connected, newest 50 orders
- `POST /api/audit-orders` — open an order: `business_name`, `country`, `website_url`, optional `repo_url`
  (public GitHub repository; makes the audit read the source code too). 409 while payments are off; the same for `/pay`
- `POST /api/audit-orders/{order_id}/pay` — confirm the payment with PayPal and start the audit; safe to repeat
- `POST /api/audit-orders/{order_id}/rerun` — run a paid audit that did not finish again, without a new payment
- `GET  /api/audit-orders/{order_id}/report` — the delivered PDF

### Connectors (`/api/connectors/*`, `backend/connectors_api.py`, admin-only)

The connector catalogue — the first step toward a Zapier/Make-style integration
library. Every route requires an authenticated admin (connectors reach external
services deployment-wide). Backed by `packages/integrations/connector_registry.py`.

- `GET  /api/connectors/` — list the connector catalogue (metadata only)
- `POST /api/connectors/webhook/send` — run the webhook action: POST a JSON event
  to a public URL. The URL clears the SSRF guard (`unsafe_target_reason`, rule 14)
  before the first request and redirects are never followed; a non-public target
  returns `{"ok": false, "error": "unsafe target: …"}` without reaching out.
### CRISPY Workflow engine (`/api/workflow/*`, `workflow/api.py`, admin-only)

The plan→execute→verify workflow runtime. Every route requires an authenticated
admin (the router carries no auth of its own; `backend/server.py` applies a
router-level admin dependency at mount time — the engine can write code). A run
pauses at the hard `awaiting_approval` gate before any code is written; no code
path can skip it.

- `POST /api/workflow/build` — create + start a run (returns 202; runs pre-gate phases async)
- `GET  /api/workflow/` — list runs, newest first (paginated, `status` filter)
- `GET  /api/workflow/{run_id}` — full run state (phases, slices, artifacts)
- `POST /api/workflow/{run_id}/approve` — lift the approval gate; begin post-gate execution
- `POST /api/workflow/{run_id}/reject` — reject the plan; the run fails
- `POST /api/workflow/{run_id}/resume` — resume a paused/interrupted run
- `POST /api/workflow/{run_id}/cancel` — cancel a non-terminal run
- `GET  /api/workflow/{run_id}/slices` · `POST /api/workflow/{run_id}/slices/{slice_id}/run`
- `GET  /api/workflow/{run_id}/artifacts[/{name}]` — artifact list / raw content
- `GET  /api/workflow/{run_id}/checks` · `POST /api/workflow/{run_id}/verify`
- `GET  /api/workflow/{run_id}/events` — positional, append-only event log (poll by `from_position`)
- `GET  /api/workflow/agents` — agent team composition (coder model ≠ reviewer model invariant)

### SEO / GEO / AIO (`/api/**/seo/*`, `backend/seo_api.py`)

Audit a website, then turn the findings into delivery artifacts. Every route
requires an authenticated user (`_get_current_user_thunk`), and every
company-scoped route additionally checks access to that company via
`get_company_access` — an audit belonging to another company answers `404`.

- `GET  /api/seo/checks` — the full SEO/GEO/AIO check catalog
- `POST /api/company/{company_id}/seo/audit` — start an audit; returns a `pending` stub immediately, poll `GET .../seo/audits/{audit_id}` for the result
- `GET  /api/company/{company_id}/seo/audits` — stored audits, most recent first
- `GET  /api/company/{company_id}/seo/audits/{audit_id}` — one complete report
- `GET  /api/company/{company_id}/seo/audits/{audit_id}/export` — export a stored audit
- `POST /api/company/{company_id}/seo/audits/{audit_id}/delegate` — create agent tasks from the delegation plan
- `POST /api/company/{company_id}/seo/audits/{audit_id}/roadmap` — Now/Next/Later roadmap, WSJF-scored
- `POST /api/company/{company_id}/seo/audits/{audit_id}/sprint` — a sprint plan from the same backlog
- `POST /api/company/{company_id}/seo/audits/{audit_id}/pipeline` — audit → portfolio → roadmap → sprint in one call
- `POST /api/company/{company_id}/seo/fix` — repo-aware auto-fixer against the company's workspace checkout

### Company onboarding (`/api/company/{company_id}/onboarding/*`, `backend/company_api.py`)

Every route requires an authenticated user and access to the company
(`get_company_access`).

- `POST /api/company/{company_id}/onboarding/questions` — questions tailored to the
  company and the user's priorities. Reads the company's public website
  (`services/company_intel.py`: homepage plus about, services, products, pricing and
  customers pages; every URL and redirect hop SSRF-checked, and each connection pinned to the address that was checked), adds the detected stack
  and the ranked `priorities`, and asks the LLM for questions that serve those
  priorities in order. Body: `domain`, `site_type`, `business_category`,
  `detected_systems`, optional `website_url` (defaults to the company's primary
  website) and `priorities` (defaults to the company's saved priorities). Returns
  `questions` (each may carry `priority_ref` and `why`), `source` (`ai` or
  `fallback`), `priorities`, `understanding` (`industry`, `summary`, `audience`) and
  `profile` (what was read from the site). Falls back to one question per top
  priority plus industry-neutral defaults when the LLM is unavailable.
- `POST /api/company/{company_id}/onboarding/answers` — turn answers into up to 3
  tasks. With `priorities` (or the company's saved ones), each task's priority comes
  from the rank of the priority it serves (#1 high, #2–#3 medium, rest low) and the
  task is tagged `priority-<n>`; a task serving none is capped at medium.

### Executive advisory (`/api/executives/*`, `backend/executive_advisory_api.py`)

The intelligent C-suite business-advisory layer (`agent/executive_advisory.py`):
CFO/CSO/COO/CMO/CPO/General-Counsel personas that ground answers in real web
research and prior-advice memory. Every model call goes through the router path
(rule 2).

- `GET  /api/executives` — list the C-suite personas (any authenticated user)
- `POST /api/executives/consult` — ask a business question; body `{question, company_id?, roles?, ground?, remember?}`. **Admin-only** because it starts real provider work (research + one call per executive + a synthesis), mirroring the budget-spending routes in `backend/ceo_router.py`. A `company_id` pulls that company's profile from the company graph as context. Returns the per-executive opinions, the synthesised recommendation, and the grounding sources.

This backend is typically used with:
- `frontend/` on port `3000`
- `backend/server.py` on port `8001`

---

### Local inference (`/api/providers/local-*`, `packages/ai/local_inference_api.py`, admin)

| Method and path | Purpose |
|---|---|
| `GET /api/providers/local-status` | Hardware (RAM, CPU), every `tier: local` provider of `config/llm/providers.yaml` with `reachable`, a classified `failure` (`unreachable`, `timeout`, `unauthorized`, `not_found`, `http_error`, `bad_response`), installed and loaded models with capabilities (Ollama `/api/show`) and context length, per role recommendations among installed models, the privacy mode, and `never_downloads: true`. |
| `POST /api/providers/local-warm` | Body `{provider_id, model}`. Loads one INSTALLED model on a local Ollama endpoint, only if it fits in free memory (`409` otherwise, or when not installed); unknown provider `404`. Never pulls a model. |

`GET /api/providers/policy` also returns `privacy_mode`, `privacy_modes`, `allow_free_cloud`, `allow_paid_effective` and `billing` (the rows of `config/llm/billing.yaml`).

### Durable runs (`/api/runs/*`, `packages/runs/api.py`, authenticated)

A run is the durable record of one unit of work; creating one queues a task and returns at once (the dispatcher executes it). Every route needs the normal bearer token; a run of another owner is a `404`, never a `403` (admins see all). Responses never contain the lease token. Event data is redacted when it is written.

| Method and path | Purpose |
|---|---|
| `POST /api/runs` | Create. Body `{title, description?, agent_id?, runtime_id?, model?, workflow_id?, parent_run_id?, budget?, deadline_seconds?}`; optional header `Idempotency-Key`. Returns `{run_id, task_id, state: "queued", created}`: `201`, or `200` with the same run when the key was already used. |
| `GET /api/runs?state=&task_id=&parent_run_id=&limit=` | The caller's runs, newest first. |
| `GET /api/runs/capabilities` | `{backend, durable_lease, recovery: "cross_host"\|"same_host"\|"none", recovery_enabled, ledger_enabled, checkpoint_durable}`. |
| `GET /api/runs/{run_id}` | The run record. |
| `GET /api/runs/{run_id}/events?after_seq=&limit=` | Persisted events ordered by `seq`; `next_after_seq` is the cursor. |
| `GET /api/runs/{run_id}/artifacts` | `{run_id, artifacts: [artifact_id], items: [metadata]}`: the run's stored artifacts (id, name, mime type, producing agent, size, sha256, owner, company, retention, `redacted`). |
| `GET /api/runs/{run_id}/artifacts/{artifact_id}` | `{ref, content, integrity_ok}`. Text is returned redacted; binary as base64 (`ref.encoding`). Owner scoped (another owner gets `404`); `409` when the stored content fails its sha256. |
| `POST /api/runs/{run_id}/cancel` | Sets `cancel_requested`. A queued or waiting run is cancelled at once (and its task set to `wont_do`); a running run stops at the worker's next heartbeat (up to `RUNS_LEASE_RENEW_SEC`). A finished run returns `409`. |
| `GET /api/runs/workers` | Admin. Composition workers (`packages/runs/fleet.py`): `{paused, draining, updated_by, updated_at, workers: [{worker_id, host, pid, started_at, last_seen, state, command, current_run, alive}]}`; workers seen in the last day. Non-admin `403`. |
| `POST /api/runs/workers/command` | Admin. Body `{command: "pause"\|"resume"\|"drain", worker_id?}`; without `worker_id` it sets the fleet switch every worker reads at the start of each tick. Pause stops new claims; drain also ends the worker's loop once it holds no run. Any other word is `422`; an unknown worker `404`. No command is ever executed as a process. |
| `GET /api/runs/{run_id}/approvals` | Pending step approvals of a composition (`ApprovalRecord`: `approval_id, action_hash, target {kind, step}, reason, state, expires_at`). Tenant checked like every run route. |
| `POST /api/runs/{run_id}/operations/{op_id}/resolve` | Admin. Body `{happened: bool, note?}`. For a composition root parked with `uncertain_side_effect` (`packages/runs/operation_resolution.py`): `happened: true` commits the operation; `happened: false` fails it so its step may run again, and only after a reconciler reported the remote effect did not happen. Returns the `OperationRecord`. Unknown run or operation `404`; run not parked on an uncertain operation, operation already settled, or `happened: false` without a reconciler's report `409`. The worker resumes the root once no operation is left executing. |
| `POST /api/runs/{run_id}/approvals/{approval_id}` | Admin. Body `{approve: bool, note?}`. Decides through `RunApprovals.decide` (named resolver, expiry) and records the decision the composer reads. The worker resumes the run only while the approval's `action_hash` still matches the outputs it was opened for. Approval of another run `404`; already decided or expired `409`. |
| `POST /api/runs/{run_id}/retry` | Finished runs only (`failed`, `timed_out`, `dead_letter`, `cancelled`): a NEW run with `retry_of` set, task re-queued. Otherwise `409`. |

```bash
curl -X POST "$BASE/api/runs" -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: nightly-report-2026-11-15" -H "Content-Type: application/json" \
  -d '{"title": "Nightly report", "description": "Summarise yesterday\u0027s failures"}'
curl "$BASE/api/runs/$RUN_ID/events?after_seq=0&limit=50" -H "Authorization: Bearer $TOKEN"
curl -X POST "$BASE/api/runs/$RUN_ID/cancel" -H "Authorization: Bearer $TOKEN"
```

Example responses (captured from the test client, memory backend): the first `POST` returns `201 {"run_id": "run_e86a...", "task_id": "task_521e...", "state": "queued", "created": true}`; repeating it with the same `Idempotency-Key` returns `200` with the same ids and `"created": false`; `POST /api/runs/{run_id}/cancel` on a queued run returns `{"run_id": "...", "state": "cancelled", "cancel_requested": true, "settled": true}`; another owner's run id returns `404`.

Not exposed over HTTP yet: starting a composition (`packages/runs/composer.py`) is Python level. Composition step approvals are decided over HTTP with `POST /api/runs/{run_id}/approvals/{approval_id}` (above). Operating guide: `docs/runbooks/durable-runs.md`.

### Scheduled tasks (`/api/admin/scheduled-tasks/*`, `backend/scheduled_tasks_router.py`, admin-only)

The dashboard's Settings → Scheduled tasks panel. Lists the loop fleet from `loops/registry.yaml` (loaded through `agent/loop_registry.py`) and every non terminal run, and stops a run with the same run-tree cancellation as `POST /api/runs/{run_id}/cancel` (`packages/runs/tree.py`). No token is `401`; a non-admin is `403`.

| Method and path | Purpose |
|---|---|
| `GET /api/admin/scheduled-tasks` | `{loops: [LoopSpec], loops_error, in_flight: [{run_id, task_id, task_title, state, owner_id, initiated_by, agent_id, cancel_requested, created_at, updated_at}], ledger_enabled}`. `loops_error` is `true` (and `loops` empty) when the registry cannot be loaded. |
| `POST /api/admin/scheduled-tasks/runs/{run_id}/stop` | Body `{confirm: true, reason?}`. Without `confirm: true` it is `400` and nothing changes. Flags the run and its descendants; a run with no worker settles to `cancelled` at once (its task to `wont_do`), a running one stops at its worker's next check. Returns `{run_id, state, cancel_requested, settled, flagged: [run_id]}`. Unknown run `404`, finished run `409`. |

## Observability request headers

Optional, case-insensitive headers read on the chat-completion entry points
(`chat_handlers.py`, `handlers/anthropic_compat.py`, and the legacy tracker in
`proxy.py`). Absent → no-op; present → forwarded into the Langfuse trace for
that request as a tag (`langfuse_obs.py`). Neither header is required by any
client; both exist only so a Claude Code client can group its own traces.

- `X-Claude-Code-Session-Id` (fallback: `X-Session-Id`) — one Claude Code
  session. Tagged as `session:<id>` and set as the trace's first-class
  `sessionId` field.
- `X-Claude-Code-Prompt-Id` — one user prompt within a session; a session can
  span several tool-call round trips, each landing as a separate trace today.
  Tagged as `prompt:<id>` and recorded into trace/generation metadata.
  Langfuse has no first-class `promptId` trace field, so it is not set as a
  top-level field the way `sessionId` is.
- `X-Claude-Code-Agent-Type`, `X-Claude-Code-Request-Class` — recorded into
  the trace's generation metadata (not tags).

---

## Supporting technical docs

- [Feature guide](features.md)
- [Configuration reference](configuration-reference.md)
- [Architecture overview](architecture/overview.md)
- [Model routing guide](model-routing.md)
- [Claude Code setup](claude-code-setup.md)
