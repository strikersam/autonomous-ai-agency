# Local-first durable agency: audit (2026-12-14)

Branch `feat/local-first-durable-agency`. Every answer below was checked against the code
on this branch, not against the docs; where a doc and the code disagreed, the code wins and
the disagreement is noted. "Verified" means a command or test was run on this machine
(Windows 11, AMD Ryzen AI Max+ 395, Ollama 0.40.22). "Read" means established from code only.

## 1. What is already durable?

| Thing | Where | Backends | Evidence |
|---|---|---|---|
| Run identity and lifecycle (`RunRecord`, the `run` state machine) | `packages/runs/models.py`, `packages/lifecycle/catalogue.py` | memory, SQLite file, MongoDB | `tests/test_runs_*.py` |
| Run lease with fencing tokens and heartbeat | `packages/runs/lease.py` | SQLite (cross process), Mongo (hermetic fake only) | `tests/test_run_lease_backends.py` |
| Side-effect ledger (intent, executing, committed, failed, reconcile) | `packages/runs/operations.py`, `side_effects.py`, `reconcilers.py` | same | `tests/test_runs_operations.py` |
| Durable approvals bound to run + action hash + target, with expiry | `packages/runs/approvals.py` (`RUNS_DURABLE_APPROVALS`, on) | same | `tests/test_runs_approvals.py` |
| Artifacts with sha256 | `packages/runs/artifacts.py` | same | `tests/test_runs_artifacts.py` |
| Checkpoint mirror | `packages/runs/checkpoints.py` | same | **was** unversioned and unchecked; now schema 2 with sha256 and fallback (`tests/test_runs_checkpoint_integrity.py`) |
| Orchestrator queue intents | `services/orchestrator_queue_durable.py` | same | default was **off**; now on (section 9 below) |
| Task records | `tasks/store.py` | SQLite, Mongo | existing task suites |

Not durable before this branch: the composition engine's in-flight execution. `Composer`
records children as runs and is restart safe, but **nothing claimed and resumed a
composition after its process died**: no worker, lease or recovery existed for
composition roots (read: `packages/runs/composer.py` had no lease; `RecoveryService` only
handles task-bound runs). Also, on SQLite, finished composer children were stuck in
`verifying` (see the bug in section 10), so even a manual re-run repeated finished steps.

## 2. Which execution paths actually use the durable run engine?

| Path | Uses `packages/runs` | How |
|---|---|---|
| `POST /api/runs` → task → `tasks/dispatcher.py` → runtime adapter | yes | task binding (`packages/runs/task_binding.py`), lease, recovery (`RecoveryService`, flag off by default) |
| Agent loop tool calls | yes, when `AGENT_REPLAY_GUARD_ENABLED` | `agent/replay_guard.py` → ledger |
| Orchestrator queue | yes, when `ORCHESTRATOR_QUEUE_DURABLE` | `services/orchestrator_queue_durable.py` |
| CRISPY workflow orchestrator | partly | `services/workflow_orchestrator.py` imports run approvals |
| Scheduled tasks admin router | reads runs | `backend/scheduled_tasks_router.py` |
| `Composer` (multi-step compositions) | records yes, execution no | now run by `CompositionWorker` (this branch) |
| `worker_main.py` (separate worker process) | yes | starts the dispatcher (and now can host the composition worker through background services) |

## 3. Which workflows still use process-local state?

Read from code: the CEO agency loop (`services/ceo_*`), the autonomy loops started in
`services/background.py::_start_autonomy_loops` (ImprovementLoop, SelfHealingAgent,
LogMonitor, TrendWatcher), Hermes in process (`services/hermes_server.py`), the agent
scheduler's in-memory state around `agent/schedule_store.py`, and the in-memory part of the
orchestrator queue (callables; the durable flag stores intents only). `services/task_queue.py`
(an in-memory priority queue) is referenced only by the lifecycle catalogue; no runtime
caller was found. Platform control overrides are applied to **one process's environment**
(`packages/config/control_overrides.py`): before this branch, a kill switch flipped in the
dashboard did not reach a separate worker process until it restarted.

## 4. Which worker processes can recover work after restart?

- The task dispatcher (web process with `RUN_BACKGROUND_IN_WEB`, or `worker_main.py`): task
  bound runs, through `RecoveryService`, only with `RUNS_RECOVERY_ENABLED` (default off).
- The orchestrator queue: re-dispatches stored intents after a restart, with
  `ORCHESTRATOR_QUEUE_DURABLE` (default now on).
- Composition roots: **none before this branch**. Now `CompositionWorker`, with
  `RUNS_RECOVERY_ENABLED`. Verified with real processes: `scripts/demo_durable_qa.py`
  hard-kills worker w1 mid step; process w2 takes the run over after w1's lease expires.
- Memory backend: nothing recovers anything (documented in `GET /api/runs/capabilities`).

## 5. Which provider integrations are genuinely local?

By host, not by name (`packages/ai/inference_policy.is_local_host`): loopback, private and
link-local addresses, `.local`/`.internal`/`.lan`, single-label hosts, `host.docker.internal`.
Configured local providers (`config/llm/providers.yaml`, `tier: local`): Ollama, LM Studio,
vLLM, LocalAI, LiteLLM (local only when its base URL is), plus `local-brain`, `llama-server`,
`colibri` in the legacy router. **A tunnel (ngrok, Cloudflare) to a home PC is not local**:
the prompt leaves the machine. Verified: Ollama on this PC answered `/api/tags`, `/api/ps`,
`/api/show`; LM Studio was classified `unreachable` (not running).

## 6. Which provider integrations require external API access?

Everything else: NVIDIA NIM, Groq, Cerebras, Gemini, OpenRouter, Anthropic, Bedrock, OpenAI,
Altare, Aerolink, MiniMax, TokenIn, Mistral, SiliconFlow, DeepSeek, Zhipu/Z.ai, Together,
DashScope, Moonshot, SambaNova, Cloudflare AI, OpenCode Zen, the Kimi web bridge,
HuggingFace. Each row is in `config/llm/billing.yaml`.

## 7. Free tier, promotional credit or paid?

`config/llm/billing.yaml`, each row with `verified_on: 2026-12-13` and its source. Summary:
`cloud_free_tier`: NVIDIA build (rate limited, for prototyping, prompts may be logged), Groq
(no card; limits tightened in December 2026), Gemini free tier (prompts may be used to
improve Google products). `promotional_credit`: Cerebras (expiring credit, needs a card).
`paid`: Anthropic, Bedrock, OpenAI, Altare (paid since 2026-11-13), Aerolink, MiniMax,
OpenRouter (except `:free` models, `cloud_free_tier`). `unknown_billing`: the rest, plus
LiteLLM and HuggingFace. Sources were mostly third-party pages and the providers' docs read
through web search on 2026-12-13; they are **not** contractual and must be re-checked
(the file says so). Several providers the old code called "free" (Cerebras, TokenIn,
SiliconFlow, Together) are not `cloud_free_tier` here, so they are refused in
`local_first_free_cloud`.

## 8. Which local models support tool calling, streaming and structured output?

Verified on this machine through Ollama `/api/show` (`GET /api/providers/local-status`):

| Model | Capabilities reported | Context | Tool call verified |
|---|---|---|---|
| `qwen3.6:35b-a3b` (Q4_K_M, ~23 GB, loaded) | completion, thinking, tools, vision | 262144 | yes: a forced `record_root_cause` call returned valid JSON arguments (OpenAI compatible `/v1/chat/completions`, 30 s); in the demo both root-cause calls came back as validated tool calls |
| `qwen2.5-coder:7b` | completion, tools | 131072 | not exercised |

Streaming: Ollama's OpenAI endpoint streams; the router's `stream` path is unchanged and was
not re-tested here. Structured output: done here by tool calls validated with Pydantic
(`RootCause`); an invalid call is kept as `unvalidated_text`, never trusted.

## 9. Which runtime adapters run without paid third-party services?

Read from `runtimes/adapters/*.py` (keys and binaries each one reads):

| Adapter | Needs | Without paid services? |
|---|---|---|
| `internal_agent` | the provider router | yes, with a local model and `local_only` |
| `hermes` | in process (ADR-005); optional `HERMES_API_KEY` for a remote one | yes in process |
| `aider`, `opencode` | the CLI binary, pointed at a model endpoint | yes with a local endpoint (not verified here) |
| `goose` | `OPENAI_API_KEY`-style config | yes only if pointed at a local OpenAI compatible server (not verified) |
| `openhands`, `docker_agent`, `delivery` | Docker | yes, local Docker (not verified here) |
| `e2b`, `workspace_baseline` (E2B path) | E2B sandbox | no (third-party sandbox service) |
| `claude_code` | `ANTHROPIC_API_KEY` | no (paid) |
| `jcode`, `prime_agent` | the proxy key | yes when the proxy routes to a local model |

The runtime contract (`runtimes/base.py`, `RuntimeCapability`, tiers) already exists and is
kept; it is not duplicated.

## 10. Which existing features could be broken by these changes?

| Change | Could break | Mitigation |
|---|---|---|
| `PROVIDER_PRIVACY_MODE` default `local_only` | **every model call on a cloud deploy with no local model** | documented as a deploy step; set `local_first_free_cloud` there before merging; `InferencePolicyBlockedError` names the mode |
| Billing classes | Cerebras and other "free" providers refused in free-cloud mode | intentional; `explicit_paid` restores them |
| CI paid gate now needs `explicit_paid` | CI autofix using a paid provider | set `PROVIDER_PRIVACY_MODE=explicit_paid` in the repo variables if that is wanted |
| `ORCHESTRATOR_QUEUE_DURABLE` default on | queue writes run records | acceptance of issue #2036 met (PR #2075, verifier PASS+NOTES); off restores the old queue |
| `SqliteTable.get` reads through the writer | read concurrency on the run layer | correctness bug fixed (finished steps were re-run); reads are small |
| writer connection uses `execute_fetchall` | none expected | fixed "cannot commit transaction - SQL statements in progress" under parallel children |
| `run_workers` collection | none; additive (SQLite `CREATE TABLE IF NOT EXISTS`, Mongo schemaless) | no migration step |

Bug found on master: `SqliteTable.get` used a pooled reader that could return a run as it was
before this process's own commit. `walk(child, succeeded)` then read `running`, the move was
refused, and children stayed in `verifying`. Reproduced 10 of 10 on master; 0 of 10 fixed;
regression test `tests/test_runs_sqlite_read_after_write.py` fails 5 of 5 on the old code.

## 11. Canonical long-running execution path

**`packages/runs` run records + `Composer` for multi-step work, executed by
`CompositionWorker`**; single-agent work stays on `POST /api/runs` → task dispatcher. Both
share one run identity, lease, ledger, approvals, artifacts and checkpoint mirror. The
orchestrator queue and CRISPY workflow engine stay for their current callers (compatibility),
and new long-running workflows register with `packages.runs.worker.register_workflow`.
Temporal and DBOS were evaluated and not adopted (`docs/adr/durable-execution-engine.md`).

## Side-effecting operations

| Operation | Ledger intent / identity | Fencing | Idempotency | Reconciliation |
|---|---|---|---|---|
| Agent tool calls (git, files, shell, PRs through tools) | `agent/replay_guard.py` → `side_effects.recorded_effect` | lease token | committed call skipped on replay | `reconcilers.py` per tool; unknown → park |
| QA report publish (new) | `qa_publish_report` op | held lease (`current_lease`) | content digest | file + digest reconciler |
| GitHub calls in `agent/github_tools.py`, `packages/bounty/github_client.py`, `services/pr_approval_gate.py` | through the agent tool path only when the agent calls them | as above | GitHub has none for PR creation | **gap**: direct service calls (bounty, PR gate) are not ledgered |
| Telegram / email | not ledgered | no | no | **gap**: a resumed run may resend a message |
| Deploy hooks | workflow dispatch only | n/a | n/a | out of agent reach |

## Gap matrix

| Requirement | Before | Now | Evidence |
|---|---|---|---|
| One durable run identity | yes (`RunRecord`) | unchanged | — |
| Durable queue, no double claims | orchestrator queue behind a flag (off) | on by default; compositions claimed under a fenced lease | `tests/test_runs_worker.py` (two workers, one SQLite file) |
| No secrets in dispatch payloads | redaction existed | **incomplete**: composition input is redacted on submit, but a numeric secret (`{"password": 12345}`) passes `redact_value` unchanged | `CompositionWorker.submit` uses `redact_value`; numeric secrets: follow-up B2 in `docs/plans/2026-12-14-local-first-durable-agency-followups.md` |
| Checkpoints: atomic, versioned, corruption detected, fallback | none of the last three | schema 2 + sha256, fallback to previous, `health()` | `tests/test_runs_checkpoint_integrity.py` |
| No false exactly-once claims; park when uncertain | ledger existed | composition recovery reconciles and parks | `test_an_uncertain_side_effect_parks_the_root_for_a_person` |
| Approvals bound to the exact action | for task runs | compositions bound by action hash, stale → re-request | `tests/test_runs_fleet_and_approvals.py` |
| Deterministic recovery, no LLM | for task runs | compositions too | `CompositionWorker._recover` |
| Kill switch across workers | per process | workers re-read DB overrides every 15 s | `packages/runs/fleet.sync_platform_controls` |
| Pause / resume / drain | none | fleet and per worker, authenticated, admin | `tests/test_runs_control_api.py` |
| Privacy modes, paid off by default | `ALLOW_PAID_BRAIN` only | three modes, fail closed, both routers | `tests/test_inference_policy.py` |
| Local capability / hardware / warm-up | none | `GET /api/providers/local-status`, `POST .../local-warm` | `tests/test_local_inference.py` + real Ollama |
| Bounded local concurrency | per gateway provider only | per local endpoint in `ProviderRouter` too | `test_local_slot_bounds_concurrency_per_local_endpoint` |
| Provider waits that hold no worker | none | `RetryLater` → `retrying`, bounded backoff | `test_no_provider_parks_the_root_in_retrying_and_it_resumes_later` |
| Real crash demo | none | `scripts/demo_durable_qa.py` (real processes, local model) | section in `docs/runbooks/worker-recovery.md` |
| A2A | — | not implemented: no interoperability requirement was found | `docs/local-first-autonomy.md` |
| Mongo recovery against a real MongoDB | unverified | still unverified (no MongoDB here) | — |
