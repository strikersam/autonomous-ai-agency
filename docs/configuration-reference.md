# Configuration Reference

Complete reference for every environment variable in `.env`. Copy `.env.example` to `.env` and fill in the values that apply to your setup. Variables not listed in `.env` use the documented defaults.

> **Most feature switches no longer need an environment edit.** 109 of the
> variables below — agent runtime selection, brain preference, autonomy loops,
> governance, routing strategy — are settable from **Dashboard → System →
> Platform Controls** (`/controls`), which stores the choice in the database and
> takes precedence over the environment. See
> [platform-controls.md](platform-controls.md). Secrets and connection URLs are
> deliberately excluded and remain environment-only.

---

## Authentication and Keys

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `API_KEYS` | (none) | If no `KEYS_FILE` | Legacy comma-separated bearer tokens. All traffic from these keys appears as `user=unknown` in Langfuse. Prefer `KEYS_FILE` for team use. |
| `KEYS_FILE` | (none) | Recommended | Path to the JSON key store (e.g. `keys.json`). Created automatically by `generate_api_key.py`. Enables per-user email/department tracking. |
| `ADMIN_SECRET` | (none) | For admin UI/API | Strong random secret for the browser admin UI and admin API. Generate: `python -c "import secrets; print(secrets.token_urlsafe(32))"` |
| `ADMIN_WINDOWS_AUTH` | `true` on Windows | No | Enable Windows credential-based admin login. Users log in with their Windows machine username and password. |
| `ADMIN_WINDOWS_ALLOWED_USERS` | (empty) | No | Comma-separated Windows usernames allowed to log in (e.g. `HOSTNAME\alice,alice`). Empty = all local users allowed. |
| `ADMIN_WINDOWS_DEFAULT_DOMAIN` | `.` | No | Default domain for username normalization. `.` means local machine. |
| `CRON_SECRET` | (none) | Recommended | Shared secret the Cloudflare cron sends as `x-cron-secret` on `POST /api/scheduler/tick` (set the same value as the worker's `CRON_SECRET`). When set, a wrong or missing header is refused (403) and `GET /api/autonomy/tick` callers carrying it skip the throttle. When unset, both ticks stay open for keep-alive but admit one anonymous call per 20 s (scheduler) / 60 s (autonomy). |
| `MCP_SECRET_TOKEN` | (none) | Yes, wherever the MCP app runs | Bearer token for the MCP server (`/mcp-internal` on the backend, and the standalone `mcp_server` container). The server fails closed: with this unset every `/mcp` call returns 401, because the endpoint exposes shell execution. render.yaml generates it on the web service; set the same value as `OPENCLAW_MCP_SECRET_TOKEN` for OpenClaw. Generate: `python -c "import secrets; print(secrets.token_urlsafe(32))"` |
| `HERMES_API_KEY` | (none) | Yes, wherever Hermes runs | Bearer token for the agency's own Hermes runtime (`services/hermes_server.py`). `POST /tasks` fails closed without it (401), and the backend's Hermes adapter sends the same value, so set it on both. render.yaml generates it on `agency-hermes` and the web service reads it via `fromService`; with in-process Hermes (`RUN_HERMES_IN_PROCESS`) both sides read the one variable. Unset means code tasks fall back to `internal_agent`. |

---

## Server Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `OLLAMA_BASE` | `http://localhost:11434` | URL of the Ollama server. Change only if running Ollama on a different machine or port. |
| `PROXY_PORT` | `8000` | Port the FastAPI proxy listens on. |
| `RATE_LIMIT_RPM` | `60` | Max requests per minute per API key. Set to `0` to disable. |
| `CORS_ORIGINS` | `*` | Comma-separated allowed browser origins, or `*` for any. Restrict for production: `https://myapp.example.com` |
| `LOG_LEVEL` | `INFO` | Log verbosity: `DEBUG`, `INFO`, `WARNING`, `ERROR`. Use `DEBUG` during setup. |

---

## Proxy Behavior

| Variable | Default | Description |
|----------|---------|-------------|
| `PROXY_INJECT_STREAM_USAGE` | `true` | Inject token usage into SSE stream chunks. Disable if your Ollama build rejects `stream_options`. |
| `PROXY_DEFAULT_SYSTEM_PROMPT_ENABLED` | `false` | Inject the configured system prompt into requests that don't include one. Disable for Claude Code and Continue (they send their own). |
| `PROXY_DEFAULT_SYSTEM_PROMPT` | (none) | Inline system prompt text. Takes precedence over `PROXY_DEFAULT_SYSTEM_PROMPT_FILE`. |
| `PROXY_DEFAULT_SYSTEM_PROMPT_FILE` | `templates/codex_local_ide_system_prompt.txt` | Path to system prompt file (relative to repo root). |
| `PROXY_STRIP_THINK_TAGS` | `true` | Remove `<think>...</think>` blocks from model responses. Recommended for DeepSeek-R1 and other reasoning models. |
| `PROXY_DEFAULT_MAX_TOKENS` | `8192` | Fallback `max_tokens` applied when the client does not send one. **Must be ≥ 4096 for Claude Code.** The old default of 1200 truncates code generation responses. |
| `PROXY_CONTEXT_PRUNING_ENABLED` | `true` | Automatically trim long `/v1/chat/completions` message histories (>80k tokens) before forwarding. Uses the 3-phase `ContextPruner`: strip `<think>` tags → per-role backward-walk → XML-wrap evicted history. Set to `false` for raw pass-through. |

---

## AI Gateway Hardening

Hardening for the OpenAI-compatible proxy (`packages/gateway/`). Every switch except the security headers defaults to off (or `0`), which leaves the proxy exactly as it was. All of them except `GATEWAY_PROMPT_POLICY_FILE` are also **Settings → Platform controls → AI Gateway** and take effect without a restart. They are read only in `packages/gateway/config.py`.

| Variable | Default | Description |
|----------|---------|-------------|
| `GATEWAY_MAX_REQUEST_BYTES` | `0` (off) | Reject request bodies larger than this many bytes with `413`. Checks `Content-Length` and counts streamed bytes. Applies to every HTTP route on the proxy. |
| `GATEWAY_SECURITY_HEADERS_ENABLED` | `true` | Add `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and `Cache-Control: no-store` to responses under `/v1/`, `/api/` and `/agent/` that do not already set them (streaming responses keep their `no-cache`). |
| `GATEWAY_TOKENS_PER_MINUTE` | `0` (off) | Per-consumer token quota per UTC minute. A consumer is the key id, or a sha256 digest for legacy keys; the raw key is never stored. Over quota returns `429` with `Retry-After`. Non-streaming JSON responses carry `X-RateLimit-Limit-Tokens` / `X-RateLimit-Remaining-Tokens`. Applies to `/v1/chat/completions` and `/v1/messages`. Tokens are counted after the response, so one request can overshoot its window. |
| `GATEWAY_TOKENS_PER_DAY` | `0` (off) | As above, per UTC day. |
| `GATEWAY_PROMPT_POLICY_ENABLED` | `false` | Enforce the policy file named by `GATEWAY_PROMPT_POLICY_FILE` on `/v1/chat/completions`. |
| `GATEWAY_PROMPT_POLICY_FILE` | (none) | Path to the policy JSON (env-only, deploy wiring): `{"deny": [regex], "allow": [regex], "prepend_system": "", "append_system": ""}`. A match on `deny` (or no match on a non-empty `allow`) returns `400 Request blocked by policy`. Patterns over 512 characters or that do not compile are dropped. The file is reloaded when its mtime changes; if it becomes unreadable the last good policy stays in force. Prompt text is never logged. |
| `GATEWAY_SANITIZER_MODE` | `off` | Redact prompts before they reach an upstream: `off`, `pii` (SSNs, Luhn-valid card numbers) or `secrets_and_pii` (also API tokens, bearer headers, connection-URI credentials, `key=value` secrets). Uses `packages/security/redact.py`. |
| `GATEWAY_USAGE_METRICS_ENABLED` | `false` | Record provider, model, tokens, latency, cost and outcome per proxied chat request and serve them at `GET /gateway/metrics` (Prometheus text). The consumer label is capped at 50 distinct values, then `other`. |
| `GATEWAY_UPSTREAM_RETRIES` | `0` (off) | Extra attempts (max 10) for a non-streaming upstream call after `429`/`502`/`503`/`504` or a connect error, with backoff, jitter and `Retry-After`, before the existing model-swap fallback. Streams are never retried. |
| `GATEWAY_PROXY_CACHE_ENABLED` | `false` | Exact-match cache for non-streaming `/v1/chat/completions` requests with `temperature: 0` and no `tools`, keyed per consumer, with `X-Cache: HIT` / `MISS`. Reuses `packages/ai/response_cache.py`, so `RESPONSE_CACHE_ENABLED=false` and its TTL / size settings also apply. |

---

## Anthropic API Compatibility / Claude Code

| Variable | Default | Description |
|----------|---------|-------------|
| `MODEL_MAP` | (built-in defaults) | Maps Anthropic model names to local Ollama model names. Format: `anthropic_name:local_name` — comma-separated. `*` is a catch-all fallback. Example: `claude-sonnet-4-6:qwen3-coder:30b,claude-opus-4-6:deepseek-r1:32b,*:qwen3-coder:30b` |

Built-in default mappings (active when `MODEL_MAP` is not set):

| Anthropic name | Mapped to |
|----------------|-----------|
| `claude-opus-4-6` | `deepseek-r1:32b` |
| `claude-sonnet-4-6` | `qwen3-coder:30b` |
| `claude-haiku-4-5-20251001` | `qwen3-coder:30b` |
| `claude-3-5-sonnet-20241022` | `qwen3-coder:30b` |
| `claude-3-opus-*` | `deepseek-r1:32b` |
| `*` (catch-all) | `qwen3-coder:30b` |

See [docs/claude-code-setup.md](claude-code-setup.md) for full Claude Code setup instructions.

---

## Agent Models

| Variable | Default | Description |
|----------|---------|-------------|
| `ROLE_REASONING_EFFORT_ENABLED` | `true` | Per-role `reasoning_effort` for Ollama thinking models: planner and judge `high`, executor and verifier `medium`. A per-role value saved on the Brain card (`reasoning_effort_by_role`) beats `OLLAMA_REASONING_EFFORT`, which beats the built-in map; a caller that already set the field is never overwritten. Off restores the single-pin behaviour. Limitation: the opt-in `LLM_ROUTER_ENABLED` path applies only the global pin — role tags travel through the default failover path. Live control: Settings → Platform controls → Brain routing. |
| `AGENT_PLANNER_MODEL` | `NVIDIA_DEFAULT_MODEL`, else `nvidia/nemotron-3.5-super-vl-120b-a12b` | Model used for task planning (breaks task into ≤5 steps, returns JSON). **On a memory-constrained free tier a heavy *reasoning* planner is the cause of the `planning: TimeoutError` failure loop** — it spends its whole token budget on thinking tokens and blows the failover deadline. Prefer a model that is cheap per call here (e.g. `qwen-3-coder-480b` on Cerebras; `nvidia/nemotron-3-super-120b-a12b` was the cheap NVIDIA choice but was retired 2026-10-30, issue #1813). Also settable from the Brain card without a redeploy. |
| `AGENT_EXECUTOR_MODEL` | `nvidia/nemotron-3.5-super-vl-120b-a12b` | Model used for code writing and file manipulation. Coding-specialist models recommended; a fast dense model avoids the same reasoning-token latency as the planner. Also settable from the Brain card. |
| `AGENT_VERIFIER_MODEL` | `NVIDIA_DEFAULT_MODEL`, else `nvidia/nemotron-3.5-super-vl-120b-a12b` | Model used to validate each code change (returns pass/fail JSON). |
| `AGENT_JUDGE_MODEL` | `AGENT_VERIFIER_MODEL`'s value | Final release-gate judge model (verdict / security / correctness). |
| `AGENT_MAX_OUTPUT_TOKENS` | `4096` | Output-token budget for agent-loop LLM calls (planner/executor/verifier). Replaces a hardcoded 16384: a reasoning model given 16384 tokens could run the planner for minutes and time out. Also settable from the Brain card as **Max tokens**; the UI/DB value wins over this env. Raise it if large file writes get truncated. |
| `AGENT_REQUEST_TIMEOUT_SEC` | `120` | Per-request timeout (seconds) for agent-loop LLM calls, passed to the failover client. Also settable from the Brain card as **Timeout (s)**; the UI/DB value wins. Lower it to fail over to a faster provider sooner, or raise it for a deliberately slow/large model. |
| `NEMOTRON_THINKING` | `false` | Whether Nemotron 3 models (the default free NVIDIA brain, e.g. `nvidia/nemotron-3.5-super-vl-120b-a12b`) think before answering. `false` sends `chat_template_kwargs.enable_thinking=false`, which cuts per-call latency several-fold on the free tier; `true` leaves the request untouched. Other models are never affected. Also a live control under Settings → Platform controls → Brain & Model Routing. |
| `AGENT_WORKSPACE_ROOT` | (repo root) | Absolute path to the workspace the agent operates on. Defaults to the directory containing `proxy.py`. |
| `AGENT_OBSERVATION_MAX_CHARS` | `12000` | Characters of each of the last few tool results (`ContextManager.mask_observations` keeps the last 4 to 7, depending on their size) that the agent shows the model; the rest is offloaded and retrievable with `read_tool_output`. Floor 1000; an unreadable value means 12000. Uncapped, four whole-file reads made a ~220k-character prompt that a local model could not read before the call timed out. Live control: Settings → Platform controls → Agent loop. |
| `AGENT_MAX_EXPLORE_CALLS` | `15` | Workspace-inspection calls (read a file, search the code, list files) one agent step may make before it must write its change; clamped to 1–50, an unreadable value means 15. Each call is a model call: on a local model at 2–3 minutes a call, 15 is most of an hour of reading per step, so runs hit their time budget with nothing written. Around 5 suits a local brain. Live control: Settings → Platform controls → Agent loop. |
| `AGENT_TOOL_OUTPUT_OFFLOAD` | `true` | Lossless tool-output offload. When on, an older tool result that `ContextManager.mask_observations` shortens is kept in a bounded store (in-memory LRU cache, 1 h TTL, bound to the agent run that produced it; also persisted to `tool_output_offload` with secrets redacted when `AGENCY_STATE_PERSISTENCE_ENABLED` is on; refs are bound to one agent run, so the DB copy lets that same run read a ref after LRU eviction or a restart, not a different worker) and the shortened text ends with `[full output: ref=out_...]`; the agent pages it back with the `read_tool_output` tool. When `false`, shortened output is lost as before and the tool is left out of the prompt and tool catalogue. Live control: Settings → Platform controls → Agent loop. |
| `AGENT_EMPIRICAL_VERIFY` | `true` | Before a step counts, byte-compile the changed Python files and run their matching `tests/test_<module>*.py`. Runs inside the E2B sandbox when one is attached (where the agent's edits live), otherwise on the host workspace in a worker thread with a secret-free environment. A passing scoped `pytest` run is what lets the judge's approval count as an independent PASS (rule 49). Tests that cannot run in the sandbox (missing dependencies, pytest exit 2/4/5) are not counted as evidence and do not fail the step. Live control: Settings → Platform controls → Agent loop. |
| `AGENT_EMPIRICAL_VERIFY_TIMEOUT` | `120` | Seconds one compile or test run may take (10–1200). Live control. |
| `AGENT_SANDBOX_INSTALL_DEPS` | `true` | Before the first scoped test run in an E2B sandbox, install the project's `requirements.txt` (falling back to `backend/requirements.txt`) there, once per sandbox, so tests can import the code under test. The base E2B image has no project packages; without this, sandbox tests could not run and no change could be verified. Adds a one-time install of up to 5 minutes per task; a failed or timed-out install is noted and not retried in that sandbox. Live control. |
| `AGENT_UI_EVIDENCE` | `true` | After the judge approves a run that changed UI files (`.html`, `.css`, `.scss`, `.jsx`, `.tsx`, `.vue`, `.svelte`), serve the E2B sandbox's working copy on its public preview host, open each changed page (up to 3; the home page for a stylesheet change) in the Browserbase cloud browser (needs `BROWSERBASE_API_KEY` and `BROWSER_AUTOMATION_ENABLED`; a local Chromium is never used, because agent-written page scripts would run on this host's network), and attach the screenshots to the task's verification report. A UI change without a screenshot for every changed page (components that need a build, no sandbox, browser down) does not pass on its own: the task waits in review for a person. Live control. |

### Anthropic provider tuning

| Variable | Default | Description |
|----------|---------|-------------|
| `ANTHROPIC_DEFAULT_EFFORT` | _(unset)_ | Default effort level for Anthropic adaptive-thinking models (`output_config.effort`). Valid values: `low`, `medium`, `high`, `xhigh`, `max`. Unset = model decides. Overridable per-request; also configurable live from Settings → Platform controls. Mirrors Claude Code's `maxEffortLevel` concept (Week 37, September 2026). |
| `ANTHROPIC_THINKING_BUDGET` | `0` | Extended-thinking token budget for legacy Anthropic models that support `thinking.type="enabled"` (e.g. claude-3.7-sonnet). Zero disables extended thinking. Not applicable to adaptive-thinking models (Opus 5, Sonnet 5, Fable 5, Mythos) — use `ANTHROPIC_DEFAULT_EFFORT` for those. |

### Amazon Bedrock — paid brain on AWS credit

| Variable | Default | Description |
|----------|---------|-------------|
| `RUNS_COMPOSITION_WORKER_ENABLED` | `false` | Start a composition worker (`packages/runs/worker.py`) with the background services. It claims queued multi-step workflow runs under a run lease, parks them for approvals and provider waits without holding a worker, and with `RUNS_RECOVERY_ENABLED` on takes over runs whose worker died. Platform control; restart. |
| `RUNS_COMPOSITION_WORKER_POLL_SEC` | `5` | Seconds between the composition worker's scans (1-300). Platform control; restart. |
| `PROVIDER_PRIVACY_MODE` | `local_first_free_cloud` | Which model providers any LLM call may reach (`packages/ai/inference_policy.py`): `local_only` (local endpoints billed `local_free` only), `local_first_free_cloud` (local first, then `cloud_free_tier` providers in `config/llm/billing.yaml`), `explicit_paid` (every provider; paid ones still need `ALLOW_PAID_BRAIN` / the stored provider policy). An unknown value fails closed to `local_only`. `local_only` on a cloud deploy with no local model refuses every call. Also in Settings → Platform controls; live. |
| `LOCAL_MODEL_MAX_CONCURRENCY` | `2` | Requests in flight to one local inference endpoint (loopback / private host) through `ProviderRouter`; the rest wait. 1–64. Also in Settings → Platform controls; live. |
| `BEDROCK_DISABLED` | `true` | Kill switch for Amazon Bedrock. While it is on, no path registers, selects or calls a Bedrock provider: the provider router (`AWS_ACCESS_KEY_ID` + `ALLOW_PAID_BRAIN`), the agent loop's Bedrock fallback, and the gateway's `bedrock` provider (`BEDROCK_BRAIN_ENABLED`) are all blocked, whatever those settings say. Set it to `false` only to use Bedrock on purpose. Also in Settings → Platform controls. Turning it **on** blocks every path immediately; turning it **off** takes effect for the provider router and the agent loop at once, but the LLM gateway only builds its Bedrock provider at start-up (or on `POST /config/reload`), so a gateway that started while the switch was on needs one of those before it can use Bedrock. |
| `BEDROCK_BRAIN_ENABLED` | `false` | Adds Amazon Bedrock (`qwen.qwen3-coder-next` on the OpenAI-compatible Mantle endpoint) to the agent brain's provider pool. Its models are billed to the AWS account but marked `paid_opt_in`, so they serve while `ALLOW_PAID_BRAIN` stays off and the Anthropic API stays closed. Also in Settings → Platform controls; takes effect on restart. |
| `AWS_BEARER_TOKEN_BEDROCK` | _(unset)_ | Bedrock API key (bearer). Secret: Render env only. Without it the provider is skipped. |
| `AWS_REGION` | `us-east-1` | Region in the Bedrock endpoint URL. |

### TokenIn — free frontier gateway

[tokenin.my.id](https://tokenin.my.id/dashboard/models) is a free, OpenAI-compatible
gateway fronting a rotating pool of frontier models (GPT-5.6, Claude Opus 4.8, Gemini
3.5 Flash, GLM 5.3, DeepSeek V4 Pro, Grok 4.6, Kimi K3, MiniMax M3, Qwen 3.8 Max,
Mimo V2.5). Every model is `$0` with a small per-model RPM cap (2–7 req/min), so it is
classified as a **free-tier** provider — the brain uses it before any paid escalation,
and on a per-model `429` the failover chain rotates to the next model in
`config/models.yaml`. Model ids carry the provider's own `myt/` prefix.

| Variable | Default | Description |
|----------|---------|-------------|
| `TOKENIN_API_KEY` | (unset) | **Secret, env-only.** Bearer key for the TokenIn gateway. Presence of this key adds TokenIn to the provider chain (priority 22, free tier). |
| `TOKENIN_BASE_URL` | `https://tokenin.my.id/v1` | Base URL override. The router appends `/chat/completions`. |
| `TOKENIN_MODEL` | `myt/glm-5.3-free` | Default model for the `router.from_env` path when no model is requested. Role presets and the full failover list live in `config/models.yaml`. |
| `TOKENIN_KEY_ROTATION` | `false` | Opt-in per-key rotation across `TOKENIN_API_KEY`, `_2`, `_3`… (see `<PROVIDER>_KEY_ROTATION` below). |
| `AGENCY_ALTARE_API_KEY` | (unset) | **Secret, env-only.** `alt_inf_…` key for the Altare AI Platform (inference.altare.global). Makes the `altare` brain provider selectable (paid tier: it joins automatic failover only when paid providers are allowed). Billed by Token Plan or API credit. |
| `ALTARE_BASE_URL` | `https://inference.altare.global/v1` | Base URL override for the Altare provider. Altare itself refuses this name and `ALTARE_DEFAULT_MODEL` on apps it hosts. |
| `SUBQ_API_KEY` | (unset) | **Secret, env-only.** Key from console.subq.ai. Makes the `subq` brain provider (SubQ Savant 1.4, 4M-token context) selectable, and adds it last in the free failover block. Free on the $0 Start tier (250 RPM); buying credits raises limits. |
| `SUBQ_BASE_URL` | `https://api.subq.ai/v1` | Base URL override for the SubQ provider. |
| `SUBQ_DEFAULT_MODEL` | `subq-savant-1.4` | SubQ's `default_model` in the LLM gateway (`config/llm/providers.yaml`). |
| `CLOUDFLARE_API_TOKEN` | (unset) | **Secret, env-only.** Token with Workers AI Read and Edit. With `CLOUDFLARE_ACCOUNT_ID` it makes the `cloudflare` brain provider selectable and adds it near the end of the free failover block. Free on the free Workers plan: 10,000 neurons a day, reset 00:00 UTC, then calls are refused. An account on Workers Paid is billed past the allowance. |
| `CLOUDFLARE_ACCOUNT_ID` | (unset) | Cloudflare account id, 32 hex digits. Without a valid one the provider counts as not configured. |
| `CLOUDFLARE_BASE_URL` | Workers AI for the account | Base URL override for the Cloudflare provider. |
| `ALTARE_DEFAULT_MODEL` | `qwen3.8-27b` | Altare's `default_model` in the LLM gateway (`config/llm/providers.yaml`). The router uses it only when the model registry lists no Altare models; otherwise a request that names no model chooses among the registered Altare models. |
| `SILICONFLOW_API_KEY` | (unset) | **Secret, env-only.** SiliconFlow key. Adds SiliconFlow (free tier, gateway priority 52) with its two zero-cost chat models, `Qwen/Qwen3-8B` and `deepseek-ai/DeepSeek-R1-Distill-Qwen-7B`. |
| `SILICONFLOW_BASE_URL` | `https://api.siliconflow.com/v1` | International endpoint. A key issued at `cloud.siliconflow.cn` needs `https://api.siliconflow.cn/v1`; the wrong one answers HTTP 401. |

### OmniRoute — self-hosted free-tier aggregator

[OmniRoute](https://github.com/diegosouzapw/OmniRoute) is a self-hosted, MIT-licensed,
OpenAI-compatible gateway that fronts many free-tier providers behind one endpoint and
does its own internal fan-out and rotation. This repo treats it as a **single** free-tier
provider so it makes exactly one attempt to OmniRoute per call — OmniRoute's own failover
runs behind that one endpoint, and nesting it inside this repo's chain would re-amplify the
`429`s the failover layer exists to avoid. It sits at the **back of the free tier** (not in
`RECOMMENDED_PROVIDER_PRIORITY`), so it is a bonus, never a default.

**It is inert until you deploy it.** With no `OMNIROUTE_API_KEY` set, the provider is not
added to the chain at all — it costs zero failover attempts. To use it, run OmniRoute
somewhere the backend can reach (its own service or a VPS — **not** a developer laptop, which
Render cannot reach), mint a scoped token on that instance with
`omniroute tokens create --name agency --scope read`, and set the two variables below.
Requiring the token is also a security choice: a networked OmniRoute with no auth is an open
LLM gateway that anyone who finds the URL can drain of your free-tier quotas.

The single configured model is `auto` (OmniRoute's own router picks). Once a call has reached
the gateway, model-discovery (`packages/ai/model_discovery.py`) reads its `/v1/models` and
subsequent calls route to the concrete ids it actually serves.

| Variable | Default | Description |
|----------|---------|-------------|
| `OMNIROUTE_API_KEY` | (unset) | **Secret, env-only.** Scoped access token minted on your OmniRoute instance (`omniroute tokens create`). Presence of this key adds OmniRoute to the free-tier chain; absence keeps it out entirely. |
| `OMNIROUTE_BASE_URL` | `http://localhost:20128/v1` | Base URL of your OmniRoute deployment. The router appends `/chat/completions`. Point this at the networked instance the backend can reach; the localhost default is for same-host dev only. |

---

## Workspace Isolation

| Variable | Default | Description |
|----------|---------|-------------|
| `AGENT_WORKSPACE_BASE` | `.workspaces/` next to `proxy.py` | Base root for all per-job isolated workspaces.  All job directories are created as hashed subdirectories under this path. |
| `WORKSPACE_TTL_HOURS` | `24` | Number of hours after job completion before the workspace becomes eligible for cleanup.  Workspaces in active states are never deleted regardless of TTL. |

---

## Feature Flags

| Variable | Default | Description |
|----------|---------|-------------|
| `FEATURE_DISABLE` | (none) | Comma-separated list of feature IDs to force-disable at startup (e.g. `async_agent_jobs,telegram_bot`).  Takes precedence over `FEATURE_ENABLE`. |
| `FEATURE_ENABLE` | (none) | Comma-separated list of feature IDs to force-enable at startup.  Can enable `beta` or `experimental` features.  Cannot enable features with maturity=`disabled`. |

See [docs/support-matrix.md](support-matrix.md) for the full list of feature IDs.

---

## Web UI (Claude Code–style)

| Variable | Default | Description |
|----------|---------|-------------|
| `WEBUI_DATA_DIR` | `.data` | Directory for server-side Web UI config storage (providers/workspaces). Not served to clients. Use a persistent volume path in production if you want provider/workspace config to survive restarts. |
| `DATA_DIR` | (unset) | Alias for `WEBUI_DATA_DIR` (kept for convenience). |
| `WEBUI_CMD_ALLOWLIST` | `pytest,rg,git,ls,cat` | Comma-separated allowlist for the admin-only command runner (`POST /admin/api/commands/run`). `git` is further restricted to safe subcommands (`status`, `diff`, `log`, `show`, `rev-parse`). |
| `DEFAULT_TEMPERATURE` | `0.2` | Default temperature used when seeding providers from env (can be overridden per provider in the Admin app). |
| `OPENAI_COMPAT_BASE_URL` | (unset) | Optional: seed a remote OpenAI-compatible provider on first boot (e.g. `https://api.openai.com`). Also accepted as `OPENAI_BASE_URL`. |
| `OPENAI_COMPAT_API_KEY` | (unset) | Optional: API key for the seeded provider. Also accepted as `OPENAI_API_KEY`. |
| `OPENAI_COMPAT_MODEL` | (unset) | Optional: default model for the seeded provider. Also accepted as `OPENAI_MODEL`. |

---

## Dashboard (React UI on :3000, API on :8001)

These settings apply to the "LLM Relay" dashboard (`frontend/` + `backend/server.py`).

| Variable | Default | Description |
|----------|---------|-------------|
| `MONGO_URL` | `mongodb://localhost:27017` | MongoDB connection string for wiki pages, sources, providers, and chat sessions. |
| `DB_NAME` | (unset) | One Mongo database for everything. Unset, each store uses its own default: `llm_platform` for the main store (users, chats, tasks, schedules), `agency_core` for the company graph, `llm_wiki_dashboard` for agent lessons, the CEO playbook and the setup wizard. Leave it as it is on a running system: a change hides the existing data. |
| `JWT_SECRET` | (random per start) | Secret used to sign access/refresh tokens. Set a stable value for production. |
| `ADMIN_EMAIL` | `admin@llmrelay.local` | Seeded admin email for the dashboard login. |
| `ADMIN_PASSWORD` | (none) | Seeded admin password. Set this explicitly before exposing the dashboard. |
| `FRONTEND_URL` | `http://localhost:3000` | Default CORS origin when a request has no Origin header. |
| `LLM_PROVIDER` | `deepseek` | Which seeded provider should be default (`deepseek`, `ollama`, `huggingface`, `openrouter`, `together`). |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Ollama base URL for the default provider. |
| `OLLAMA_MODEL` | `llama3.2` | Default model for the seeded Ollama provider. |
| `HF_TOKEN` | (unset) | Hugging Face token for the seeded HF provider (also accepted as `HUGGINGFACE_API_TOKEN`). Optional but recommended. |
| `HF_BASE_URL` | `https://router.huggingface.co` | OpenAI-compatible Hugging Face router base URL. |
| `HF_MODEL_ID` | `Qwen/Qwen2.5-Coder-7B-Instruct` | Default model for the seeded Hugging Face provider. |

---

## Langfuse Observability

| Variable | Default | Description |
|----------|---------|-------------|
| `LANGFUSE_PUBLIC_KEY` | (none) | Langfuse project public key (starts with `pk-lf-`). |
| `LANGFUSE_SECRET_KEY` | (none) | Langfuse project secret key (starts with `sk-lf-`). |
| `LANGFUSE_BASE_URL` | `https://cloud.langfuse.com` | Langfuse instance URL. Change for self-hosted. Also accepted as `LANGFUSE_HOST`. |
| `LANGFUSE_USE_HTTP_ONLY` | `false` | Force REST-only ingestion (no Python SDK). Use if SDK has SSL or compatibility issues. |
| `LANGFUSE_FLUSH_AT` | (auto) | SDK event batch size before flush. Set to `1` for low-latency event delivery. |
| `COMMERCIAL_EQUIVALENT_PRICES_FILE` | (none) | Path to JSON file with custom pricing overrides. See [Langfuse observability guide](langfuse-observability.md). |
| `COMMERCIAL_EQUIVALENT_PRICES_JSON` | (none) | Inline JSON pricing override. Takes precedence over file. |

---

## Infrastructure Cost Tracking

Used to calculate the true cost of local inference and emit it to Langfuse.

Measure your actual values with GPU-Z, HWiNFO64 (Windows) or `nvidia-smi` (Linux) under inference load, or use a wall-outlet power meter for the most accurate whole-system reading.

| Variable | Default | Description |
|----------|---------|-------------|
| `INFRA_GPU_ACTIVE_WATTS` | `150` | GPU power draw during active inference (W). Typical ranges: Intel AI PC iGPU: 30–50W; RTX 4080: 150–200W; RTX 4090: 200–300W. |
| `INFRA_GPU_IDLE_WATTS` | `20` | GPU power when model is loaded but idle (W). |
| `INFRA_SYSTEM_WATTS` | `50` | CPU, RAM, SSD, and overhead (W). |
| `INFRA_ELECTRICITY_USD_KWH` | `0.12` | Your electricity rate in USD/kWh. Check your utility bill. US average ~$0.12; EU varies $0.15–0.35. |
| `INFRA_HARDWARE_COST_USD` | `2000` | Total purchase cost of inference hardware (GPU + system). Used for amortization. |
| `INFRA_AMORTIZATION_MONTHS` | `36` | How many months to spread the hardware cost over (36 = 3 years). |
| `INFRA_MODEL_STORAGE_GB` | (optional) | Model weights disk footprint (GB). Informational only. |
| `INFRA_STORAGE_USD_GB_MO` | `0.023` | Storage cost per GB/month. Default: AWS S3 pricing. Adjust for your NAS/SSD cost. |
| `COST_ATTRIBUTION_LABEL` | (unset) | Project / billing-group label stamped on every cost record (`packages/ai/cost_tracker.py`, `services/cost_attribution.py`) whose caller passes none. One label; only the first comma entry is used. Unset records no label and the cost summary is unchanged. Admin-panel control (Settings → Platform controls), read at call time, so an override applies without a restart. Filter with `GET /api/metrics/cost-attribution?label=<label>`. |

**Preset examples:**

```env
# Intel AI PC (Lunar Lake / Meteor Lake with Arc iGPU)
INFRA_GPU_ACTIVE_WATTS=35
INFRA_GPU_IDLE_WATTS=8
INFRA_SYSTEM_WATTS=25
INFRA_HARDWARE_COST_USD=1500

# RTX 4090 workstation
INFRA_GPU_ACTIVE_WATTS=250
INFRA_GPU_IDLE_WATTS=20
INFRA_SYSTEM_WATTS=80
INFRA_HARDWARE_COST_USD=3500

# Mac Studio M4 Ultra
INFRA_GPU_ACTIVE_WATTS=90
INFRA_GPU_IDLE_WATTS=15
INFRA_SYSTEM_WATTS=20
INFRA_HARDWARE_COST_USD=3000
```

---

## Telegram Bot

| Variable | Default | Description |
|----------|---------|-------------|
| `TELEGRAM_BOT_TOKEN` | (none) | Bot token from @BotFather. Required to run `telegram_bot.py`. |
| `TELEGRAM_CHAT_ID` | (none) | Single-operator shortcut: your numeric Telegram user ID. Falls back for `TELEGRAM_ALLOWED_USER_IDS`, `TELEGRAM_ADMIN_USER_IDS`, and `TELEGRAM_NOTIFY_CHAT_IDS` (bot auth AND the Telegram approval-gate / notification pushes). Set the more specific vars below only if they need to differ. |
| `TELEGRAM_ALLOWED_USER_IDS` | (none) | Comma-separated Telegram user IDs that can use the bot (read-only commands). Get IDs via @userinfobot. Falls back to `TELEGRAM_CHAT_ID` if unset. |
| `TELEGRAM_ADMIN_USER_IDS` | (none) | Subset of `ALLOWED` that can run service control and key management commands, **and** approve/reject Telegram approval-gate runs. Falls back to `TELEGRAM_CHAT_ID` if unset. |
| `TELEGRAM_NOTIFY_CHAT_IDS` | (none) | Comma-separated chat IDs that receive task-completion and approval-gate notifications. Falls back to `TELEGRAM_CHAT_ID`, then `TELEGRAM_ADMIN_USER_IDS`, then `TELEGRAM_ALLOWED_USER_IDS`. |
| `TELEGRAM_WEBHOOK_ENABLED` | `false` | Switch the bot's inbound transport from getUpdates long-polling to a webhook. When true **and** `TELEGRAM_WEBHOOK_SECRET` is set, startup registers `setWebhook` at `${RENDER_EXTERNAL_URL}/api/telegram/webhook` (or `SELF_BOOTSTRAP_URL` when that is unset; with neither, the poller runs) and does **not** start the poller (a set webhook and getUpdates are mutually exclusive). Recommended on Render: it removes the failure mode where inline buttons go dead because the background poll task stopped while cards (sent by independent direct calls) keep arriving. |
| `TELEGRAM_WEBHOOK_SECRET` | (none) | Shared secret Telegram echoes in the `X-Telegram-Bot-Api-Secret-Token` header on every webhook POST; it is the `/api/telegram/webhook` endpoint's authentication (a mismatch or unset secret is a flat 403). Mandatory for webhook mode. Must be 1–256 chars of `[A-Za-z0-9_-]`; use a long random value. |
| `TELEGRAM_PROXY_API_KEY` | (none) | API key the bot uses to call `/admin/*` endpoints. Use your `ADMIN_SECRET` value here. |
| `PROXY_BASE_URL` | `http://localhost:8000` | Proxy URL the bot calls. Change if running the bot on a different machine than the proxy. |

See [docs/telegram-bot.md](telegram-bot.md) for full setup instructions.

---

## Model Storage and Executable Paths

| Variable | Default | Description |
|----------|---------|-------------|
| `OLLAMA_MODELS` | `~/.ollama/models` | Directory where Ollama stores downloaded model weights. Recommended: `D:\aipc-models` (Windows), `/mnt/data/ollama-models` (Linux). Needs lots of free space. |
| `OLLAMA_EXE` | (auto-detect) | Explicit path to `ollama.exe` or `ollama` binary. Only needed if Ollama is not on `PATH`. Windows AI PC example: `C:\Users\<you>\AppData\Roaming\aipc\runtime\ollama\ollama.exe`. |
| `PYTHON_EXE` | (auto-detect) | Explicit path to Python. Needed on Windows if `python` opens the Store app. Example: `C:\Users\<you>\AppData\Local\Programs\Python\Python312\python.exe` |
| `CLOUDFLARED_EXE` | (auto-detect) | Explicit path to `cloudflared.exe`. Default install: `C:\Program Files (x86)\cloudflared\cloudflared.exe`. |
| `NGROK_EXE` | (auto-detect) | Explicit path to `ngrok` binary. Auto-detected from pyngrok's download location if blank. |

---

## Render MCP — platform debugging and environment monitoring

Gives the agency the view of Render that `agent/log_monitor.py` cannot have:
build failures, OOM kills, restart loops, stalled deploys, and memory pressure
all happen where no Python process was alive to log them. Full guide:
[`docs/render-mcp.md`](render-mcp.md).

In production the MCP server runs as the `agency-render-mcp` service declared in
`render.yaml` (built from `Dockerfile.render-mcp`), reached over Render's private
network. The loop is **on by default**; the only thing an operator must supply is
`RENDER_API_KEY`, which cannot be committed.

| Variable | Default | Description |
|----------|---------|-------------|
| `RENDER_API_KEY` | (empty) | Render API key (dashboard → Account Settings → API Keys). The one required manual step. |
| `RENDER_MCP_URL` | `http://127.0.0.1:10000/mcp` | Streamable-HTTP endpoint. The loopback default suits local development; `render.yaml` sets `http://agency-render-mcp:10000/mcp` in production. |
| `RENDER_WORKSPACE_ID` | (empty) | Render workspace (owner) ID, passed as `workspaceId` on every resource tool call. Upstream deprecated implicit session-scoped selection. |
| `RENDER_SERVICE_IDS` | (empty) | Comma-separated service IDs the monitoring loop watches. Empty means discover every service in the workspace. |
| `RENDER_OPS_ENABLED` | `true` | Master switch for the autonomous monitoring loop. Only honoured when `RENDER_API_KEY` is also set — that credential check is what makes defaulting it on safe, not a second off-switch. |
| `RENDER_OPS_INTERVAL_SECONDS` | `600` | Poll interval, floored at 60s. Under the ~15-minute free-plan idle timeout so the sidecar stays warm. |
| `RENDER_MCP_ALLOW_WRITES` | `false` | Permit mutating Render tools (`trigger_deploy`, `update_environment_variables`, `create_*`). The monitoring loop stays read-only regardless. |

The `agency-render-mcp` service itself takes no secrets: in HTTP mode it reads
the Render token per-request from the caller's `Authorization` header, so the
only key involved is the backend's.

## Altare MCP (platform monitoring)

The same view for Altare, which hosts the backend since 2026-12. Guide:
[`docs/altare-mcp.md`](altare-mcp.md).

| Variable | Default | Description |
|----------|---------|-------------|
| `AGENCY_ALTARE_TOKEN` | (empty) | **Secret, env-only.** Altare team API token (Team → Settings → API tokens) with `servers:view` and `servers:console`. Not `AGENCY_ALTARE_API_KEY`, which is for Altare's model API. |
| `AGENCY_ALTARE_APPS` | (empty) | Comma-separated app names or ids to watch. Empty means every app the token can see. |
| `ALTARE_OPS_ENABLED` | `true` | Deploy monitor on/off. Live Platform control. Dormant without `AGENCY_ALTARE_TOKEN`. |
| `ALTARE_OPS_INTERVAL_SECONDS` | `600` | Poll interval, floored at 60s. Live Platform control. |
| `AGENCY_DEPLOY_HOOK_SECRET_URL` | (empty) | **Secret, env-only.** Altare deploy hook (Deployments → Deploy hooks), https only. The running build calls it when a merge is not live after ten minutes. |
| `DEPLOY_CATCHUP_ENABLED` | `true` | Repeat dropped deploys on/off. Live Platform control. Dormant without `AGENCY_DEPLOY_HOOK_SECRET_URL`. |
| `DEPLOY_WAIT_FOR_TASKS` | `false` | Deploy a merge only when no task is running. Live Platform control. Needs `AGENCY_DEPLOY_HOOK_SECRET_URL` and "When you push: Do nothing" in Altare ([setup](altare-mcp.md#deploys-that-wait-for-running-tasks)). |
| `DEPLOY_MAX_WAIT_MINUTES` | `60` | Deploy after this long even if a task still runs (1 to 720). Live Platform control. |
| `WORKER_FINISH_MINUTES` | `0` | Worker only, environment only: how long a stopping `worker_main.py` waits for its running tasks (0 to 720). Docker's `stop_grace_period` must be longer. |
| `RUN_BACKGROUND_IN_WEB` | `true` | `false` on the web service when a separate worker runs the tasks; the web process then starts no task, CEO cycle or schedule itself. Deploy wiring, environment only. |

## Browser automation for agents

Gives agents a real browser (the `browse_page` tool) so they can read
JavaScript-rendered pages and verify a deployed UI, not just fetch raw HTML.
Zero-key internet reading (`fetch_url`, `web_search`, `fetch_rss`,
`youtube_transcript`) is always on and needs none of this — these variables only
add the interactive browser.

**Browserbase is the low-RAM path and the recommended one.** With a Browserbase
key set, the browser runs in Browserbase's cloud and the backend only connects to
it over CDP, so this process never launches a local Chromium (~400MB resident) and
does not need the browser binaries in its image. Without a key it falls back to a
local headless Chromium, which does.

| Variable | Default | Description |
|----------|---------|-------------|
| `BROWSER_AUTOMATION_ENABLED` | `false` | Master switch for the real browser behind `browse_page` and UI screenshots. Off by default. Also a Platform Control. When it is off, or the browser fails to start (a Browserbase 5xx or 403), `browse_page` returns the page's plain text from `fetch_url` with a note, and after a start failure the browser is skipped for 10 minutes instead of being retried on every call. |
| `BROWSERBASE_API_KEY` | (empty) | Browserbase API key. When set, agents use the remote cloud browser (no local Chromium). Secret — env-only, never committed. |
| `BROWSERBASE_PROJECT_ID` | (empty) | Optional Browserbase project ID, appended to the CDP connect URL. |
| `EXA_API_KEY` | (empty) | Secret, env-only. Exa Contents API key for the R13 page-access benchmark (`scripts/r13_page_access_bench.py`). The free Starter plan credits cover a 20-link run. |
| `BROWSER_USE_API_KEY` | (empty) | Secret, env-only. Browser Use Cloud v4 key for the R13 page-access benchmark (`scripts/r13_page_access_bench.py`), which opens the returned CDP URL with `agent.browser.BrowserSession`. Free plan; billed per minute with a 1-minute minimum per browser. |

The R13 benchmark `scripts/r13_page_access_bench.py` also uses `BROWSERBASE_API_KEY` / `BROWSERBASE_PROJECT_ID` through `agent.browser.BrowserSession`, and the `HOODY_SSH_HOST` / `HOODY_SSH_KEY` / `HOODY_SSH_HOST_KEY` keys above to run Chromium in the `agency-backend:worker` image on Hoody. A backend with missing credentials is skipped with a clear status; no paid plan or key is created.
| `PLAYWRIGHT_MCP_URL` | (empty) | Optional external Playwright MCP server (`npx @playwright/mcp --port <n>`). Set this instead of Browserbase to route browser tools through an MCP server. |
| `WEB_REACH_ALLOWED_DOMAINS` | (empty) | Comma-separated list of domains (and their subdomains) that agents may fetch via the `fetch_url`, `search_web`, and `fetch_rss` tools. **Default empty = all public hosts allowed** (existing behaviour). When set, any URL whose host is not in this list is refused before the network request is made. Example: `example.com,github.com`. |
| `IMPROVEMENT_TEST_SCAN_ENABLED` | `false` | Lets the improvement loop (`agent/improvement_loop.py`) run the whole pytest suite inside the serving container to look for failing tests, at its scan interval (`IMPROVEMENT_SCAN_INTERVAL_HOURS`, default 6). Off by default: on Render's free instance (0.15 vCPU, 512 MB) the suite could not finish inside the scan's 120 s timeout, so each run pinned the CPU for two minutes and produced nothing; CI runs the suite on every pull request. The loop's first scan also waits 15 minutes after start so it never joins the boot rush. Live control: Settings → Platform controls → Platform Operations. |
| `MODEL_AUTO_HEAL_ENABLED` | `true` | Replaces retired models automatically, for every provider. A model counts as retired when it answers 404/410 on 2 real calls and the provider's own `/models` listing no longer includes it, or after 3 such failures in 6 hours while still listed. A replacement is never taken from `DENIED_MODEL_IDS`. The saved brain config and provider default models then move to the first live model in that provider's catalogue list, else a chat model the key serves. Nothing changes when the provider's listing cannot be read. `false` leaves a retired model configured until changed by hand. Live control: Settings → Platform controls → Brain & Model Routing. |
| `PROVIDER_AUTO_DISABLE_REPROBE_HOURS` | `6` | How long a brain provider auto-disabled for an invalid or expired key (HTTP 401/403) stays out of the failover chain before it is probed once more. A failed probe switches it off for another window. Updating the key does not clear the switch-off: switch the provider back on in the Providers screen to use a rotated key before the window ends. A provider switched off by hand is never re-probed. Auto-disables written before this setting existed (no expiry) are re-probed on the next read. `0` restores the old behaviour: switched off until re-enabled by hand. Range 0-720. Live control: Settings → Platform controls → Brain & Model Routing. |
| `PROVIDER_FUNDS_QUARANTINE_HOURS` | `24` | How long a brain provider that answers "needs credits / payment" stays out of the failover chain. Applies to HTTP 402, and to 400/403/429 refusals whose body names credit, billing or payment (OpenAI `insufficient_quota`, Anthropic "credit balance is too low"). Daily free quotas that reset (Gemini "exceeded your current quota", Groq tokens-per-day) and rate limits are not affected. The provider shows on the doctor and Providers screen with its return time and is re-tried automatically when the window ends. Also how long Browserbase is skipped (the local browser serves) after its 402 "browser minutes limit reached". `0` restores the old behaviour: switched off until re-enabled by hand. Range 0-720. Live control: Settings → Platform controls → Brain & Model Routing. |
| `WEB_REACH_EGRESS_IDENTITY_GUARD` | `false` | Refuses any agent web request whose URL, search query or body contains an address listed in `OPERATOR_EMAILS`, before the request leaves the process and before any DNS lookup (the hostname is one of the places an address can be smuggled out). The refusal is generic and emits a `safety_event` with no address, host or query in it. Inert while `OPERATOR_EMAILS` is empty. Live control: Settings → Platform controls → Governance & Safety. |
| `OPERATOR_EMAILS` | (empty) | Comma-separated operator addresses that must never leave the process on an agent's outbound request. Read only when `WEB_REACH_EGRESS_IDENTITY_GUARD` is on. Example: `me@example.com`. |
| `WEB_REACH_ENABLED` | `true` | Master switch for agent web access. When `false`, `fetch_url`, `youtube_transcript`, `web_search`, `fetch_rss` and `browse_page` refuse every call before any network request and are left out of the agent's tool prompt. Live control: Settings → Platform controls → Governance & Safety. |
| `AGENT_DELEGATION_ENABLED` | `false` | Lets an executing agent hand work to a specialist asynchronously through the task store (`delegate_to_specialist`) and poll it (`check_delegation`). Delegated tasks carry source `agent-delegation`, cannot delegate again (depth 1), and outward-facing work still parks for approval. When `false` both tools refuse and are left out of the agent's tool prompt. Live control: Settings → Platform controls → Governance & Safety. |
| `AGENT_DELEGATION_MAX_PER_SESSION` | `5` | Maximum tasks one parent agent session may delegate. Live control. |
| `AGENT_CODE_MODE_ENABLED` | `true` | Code Mode: lets the executing agent call `run_code(code)` to batch several read-only tool calls into one interpreted Python-subset program, so intermediate results stay out of the prompt (`agent/code_mode.py`). Every inner call still passes the governance gate; write tools stay one-per-turn. When `false`, `run_code` is left out of the tool prompt and refused. Live control: Settings → Platform controls → Governance & Safety. |
| `AGENT_CODE_MODE_HOLDOUT_PERCENT` | `10` | Share of agent steps (0–100) run without `run_code`, picked by a stable hash of session and step, as the comparison group for `GET /api/admin/agent/code-mode/metrics`. `0` gives every step `run_code` and stops the comparison. Live control. |
| `AGENT_CODE_MODE_COMPACT_CATALOG` | `false` | While Code Mode is on, the executor gets a one-line tool index instead of the full tool catalogue and looks arguments up with `tools.describe()` inside `run_code`. Live control. |
| `AGENT_CODE_MODE_MCP_ENABLED` | `true` | `run_code` programs may call read-only tools of configured MCP servers as `mcp.<server>.<tool>(...)` (Render today, when `RENDER_API_KEY` and `RENDER_MCP_URL` are set). Only tools annotated read-only and non-destructive, or `list_`/`get_` tools not marked destructive; results are redacted. Live control. |
| `AGENT_CODE_MODE_OPENAPI_ENABLED` | `true` | `run_code` programs may call GET operations of API connectors as `api.<name>.call(...)`: the built-in `github` (on when `GH_PAT` is set) and `render` (on when `RENDER_API_KEY` is set), plus any declared in `config/code_mode_openapi.yaml` (by `spec_url` or inline `operations`; an entry can override or disable a built-in). URLs SSRF-checked, host pinned, redirects refused; tokens stay server-side. A user-initiated run gets the built-ins only with its own GitHub token, or with the server tokens when `ORCHESTRATOR_ALLOW_SERVER_TOKEN_FOR_USER_RUNS` is on (the same guard as pushes). Live control. |
| `AGENT_CODE_MODE_WRITES_ENABLED` | `false` | Code Mode phase 6: a `run_code` program may propose `edit_file` / `write_file` calls (at most 5). Each is applied only after the syntax and safety checks, the Verifier, and a human approval in the governance Approvals queue (expiry denies). Only the agent loop honours it; `/api/code-mode/mcp` stays read-only. Live control, high risk. |
| `AGENT_CODE_MODE_SNIPPETS_ENABLED` | `true` | Agents may save a `run_code` program (`save_snippet`) and re-run it as `snippets.run(name, key=value)`, scoped per user. Live control. |
| `CODE_MODE_MCP_SERVER_ENABLED` | `true` | Serves `POST /api/code-mode/mcp`, the agency API as a two-tool (`search`, `execute`) MCP server, GET only, with the caller's own permissions. Off: 404. Live control. |
| `WEB_REACH_BLOCKED_DOMAINS` | (empty) | Comma-separated list of domains (and their subdomains) that agents are always denied, regardless of the allow list. **Default empty = no extra blocks**. Evaluated before the allow list. Example: `ads.example.com`. |

Both checks run inside `agent/web_reach.py::_egress_policy_reason()` *after* the
SSRF guard — a permissive allow-list can never open a loopback or private-network
hole, because the private-address SSRF check runs unconditionally first.

On **Providers → MCP**, the `playwright` row reflects this: a reachable
`PLAYWRIGHT_MCP_URL` shows `connected`; otherwise an enabled Browserbase setup
shows a green `available` (browser served in-process); with neither it stays
`unconfigured` with a reason naming both fixes. `SEO_BROWSER_BACKEND` (see Feature
Flags) selects the same two backends for the SEO crawler independently.

### Code graph (`agent/code_graph.py`)

Structural code queries for agents — `code_trace` (callers/callees), `code_search`
(symbols by regex) and `code_impact` (functions a branch's diff can affect) — across
162 languages, via the [codebase-memory-mcp](https://github.com/DeusData/codebase-memory-mcp)
CLI. Opt-in: the native indexer is not in the default image, and a `full` index of
a large repository is too heavy for the 512MB Render free tier (`fast` fits). Enable on a self-hosted
install with `pip install codebase-memory-mcp` and `CODE_GRAPH_ENABLED=true`; on
Render, set `INSTALL_CODE_GRAPH=true`, `CODE_GRAPH_ENABLED=true` and
`CODE_GRAPH_MODE=fast`. The
tools are registered, and advertised to the executor, only when the flag is on
**and** the binary is found; the `codebase-memory` row on **Providers → MCP** says
which of the two is missing.

| Variable | Default | Purpose |
|----------|---------|---------|
| `CODE_GRAPH_ENABLED` | `false` | Register the code-graph tools for agents. |
| `CODE_GRAPH_BIN` | `codebase-memory-mcp` | Binary name or absolute path. |
| `CODE_GRAPH_TIMEOUT_SECONDS` | `180` | Upper bound for one (incremental) index of the workspace. |
| `CODE_GRAPH_MODE` | `full` | `index_repository --mode`: `full`, `moderate` or `fast`. `fast` builds the call graph without semantic edges; on this repo it peaked at ~65MB and ~7 CPU-seconds versus ~395MB and ~34 for `full`, with the same trace results. Use `fast` on the 512MB Render tier. An unknown value falls back to `full` with a warning. |
| `INSTALL_CODE_GRAPH` | `false` | Docker build arg (`Dockerfile.backend`, the image Render builds): `true` installs `codebase-memory-mcp` and pre-downloads its binary (~300MB) into the image. On Render, set it as a service env var — Render passes env vars to the Docker build. |

### Memory management

Not Render-MCP related — these tune the backend process allocator and the
in-process memory guard (`services/memory_guard.py`) so RSS does not creep to
the 512MB free-instance OOM ceiling.

| Variable | Default | Purpose |
|----------|---------|---------|
| `MALLOC_ARENA_MAX` | `2` (Dockerfile/render.yaml) | Caps glibc per-thread malloc arenas. This async service runs many threads (motor, httpx, APScheduler, `asyncio.to_thread`); glibc's default of up to 8×CPU arenas retains freed memory per-arena and inflates RSS until the 512MB instance OOM-restarts. Raise only on a ≥2GB instance. |
| `MALLOC_TRIM_THRESHOLD_` | `100000` (Dockerfile/render.yaml) | Bytes of free space at the top of the heap before glibc returns it to the OS. Low value keeps the baseline down; mid-arena fragmentation is handled by the memory guard's explicit `malloc_trim(0)`. |
| `MEMORY_GUARD_ENABLED` | `true` | In-process loop that periodically runs `gc.collect()` + glibc `malloc_trim(0)` to hand freed pages back to the kernel — the piece automatic top-of-heap trimming misses. Fail-soft; skips the trim on non-glibc libc. |
| `MEMORY_GUARD_INTERVAL_SEC` | `180` | How often the memory guard sweeps, floored at 30s so a bad value cannot busy-loop. A trim is microseconds, so the cost is negligible. |
| `WATCHDOG_ENABLED` | `true` | The [uptime watchdog](runbooks/uptime-watchdog.md) on Cloudflare may start or restart the app. Turn it off a few minutes before you stop the app on purpose. Also in Settings → Platform controls. |
| `MEMORY_RESTART_PERCENT` | `90` | When memory is still above this share of the container's limit after two cleanups in a row, the watchdog restarts the app. 0 = never. Needs `MEMORY_GUARD_ENABLED`. |
| `ALTARE_POWER_TOKEN` | — | **Cloudflare Worker secret, not a backend variable.** Altare token with only `servers:power`, used by the uptime watchdog. `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` on the Worker switch on its messages. |
| `ALTARE_TEAM_ID`, `ALTARE_APP_ID`, `BACKEND_ORIGIN` | in `wrangler.jsonc` | Which app the watchdog checks and starts. Worker variables. |
| `DISK_GUARD_ENABLED` | `true` | Deletes task folders whose run has ended, at startup and regularly, and refuses a new task while the disk is nearly full (task folders over budget, app above 85% of the plan, or under 500 MB free). Off: only the startup cleanup runs. Also in Settings → Platform controls. |
| `DISK_GUARD_INTERVAL_SEC` | `600` | Seconds between two cleanups (60–86400). |
| `TASK_DISK_BUDGET_MB` | `5120` | The most all task folders together may use (at least 256). |
| `APP_DISK_LIMIT_MB` | `0` | Disk size of the hosting plan. `0` is automatic: 15360 (15 GB) on Altare, no limit elsewhere. Altare does not stop writes at the plan's size, so the app measures its own use. |
| `BLOCKED_TASK_RETIRE_SEC` | `21600` (6h) | How long a task may sit BLOCKED before the self-heal loop retires it to terminal FAILED. A blocked task has already exhausted its dispatch-retry budget, so leaving it lets the autonomous loop resurrect and re-run it on every restart; retiring caps the backlog and stops the churn. Read at call time (tunable without restart). FAILED stays reopenable by a human. |
| `SELF_HEAL_PURGE_ENABLED` | `true` | Whether the self-heal loop deletes aged terminal (done/failed) tasks to keep the Task Board tidy. Set `false` to keep full task history. |
| `SELF_HEAL_PURGE_DAYS` | `3` | Age (days) past which a DONE/FAILED task is purged. Only terminal statuses are eligible and nothing newer than the cutoff is touched, so in-flight or retryable work is never removed. |
| `AGENCY_GATE_OUTWARD_FACING` | `true` | Promote outward-facing autonomous tasks — those that leave the repo with no merge in between (`deploy`, `release`, `runtime_change`, or tagged `deploy`/`release`/`external-write`/`irreversible`/`risk:*`) — to `requires_approval` at dispatch, so they are held before running. While `AGENCY_FULL_AUTONOMY` and `AGENCY_REVIEW_AUTOPILOT` are on, the reviewer decides and nobody is asked; otherwise you get a Telegram Approve/Reject prompt. Work that only commits to an agent branch and opens a PR (bug fixes, features, issue intake) is not gated here: its pull request merges only after the independent verifier and every required check passed (see `AGENCY_FULL_AUTONOMY`). Set `false` to stop pre-run prompts entirely. Editable live in Settings → Platform controls. |
| `AGENCY_AUTO_TRIAGE` | `true` | CEO triage on the dispatcher's cadence: approve parked tasks that were auto-gated but no longer need a human, reject parked duplicates of already-open tasks, and queue fix tasks for open error alerts on the dashboard bell. Deliberately gated tasks (deploys, auth/secrets, 🔴 trend items) are never touched. Set `false` to disable. Editable live in Settings → Platform controls. |
| `AGENCY_TRIAGE_APPROVE_TRENDS` | `true` | Let CEO triage approve trend-scanner tasks that propose a code change (created waiting for approval). The agent opens a PR, which merges only with green CI and an independent verifier's pass, or by hand when `AGENCY_FULL_AUTONOMY` is off. Trend text comes from outside sources — review those PRs accordingly. Editable live in Settings → Platform controls. |
| `AGENCY_AUTO_TRIAGE_EVERY_POLLS` | `60` | Dispatcher polls between CEO triage passes (~5 min at the default 5 s poll). `0` disables. Editable live in Settings → Platform controls. |
| `SAM_AVATAR_ENABLED` | `true` | Show SAM as a floating avatar in the bottom-left corner of every dashboard screen (desktop and mobile). It talks to the same SAM agent as Assistant → Voice. Editable live in Settings → Platform controls. |
| `SAM_AVATAR_SCOPE` | `admins` | Who sees the SAM avatar when it is on: `admins` or `all`. Delegating tasks and running CEO triage through SAM stay admin-only either way. Editable live in Settings → Platform controls. |
| `PORTFOLIO_MATERIALIZE_ENABLED` | `true` | Turn committed portfolio initiatives into executable tasks. Editable live in Settings → Platform controls. |
| `PORTFOLIO_AUTO_MATERIALIZE_EVERY_POLLS` | `60` | Dispatcher polls between automatic portfolio intake passes (~5 min at the 5 s poll). The dispatcher also runs a pass about once a minute whenever nothing is queued or running, so agents are not idle while portfolio work remains. Each pass rebuilds the board if stale, closes duplicate portfolio tasks, syncs task state onto the board (done work leaves the queue), retries failed portfolio tasks, and queues the top-WSJF initiatives. `0` turns both off. Editable live in Settings → Platform controls. |
| `PORTFOLIO_MATERIALIZE_MAX` | `3` | Initiatives turned into tasks per intake pass (automatic or manual). Editable live in Settings → Platform controls. |
| `PORTFOLIO_RETRY_MAX` | `2` | How many times a FAILED portfolio task is re-queued on its own before it waits for a human. `0` never retries. Editable live in Settings → Platform controls. |
| `SESSION_RETRO_ENABLED` | `true` | Hourly, the task dispatcher mines recent agent sessions for failures that keep repeating and files each cluster as an improvement issue for the fix pipeline. No LLM calls. Editable live in Settings → Platform controls. |
| `SELF_COMPANY_CONSOLIDATE_ENABLED` | `true` | At startup, merge every copy of the platform's own company into one (`services/self_company.py`). Copies are matched by a platform domain (Worker frontend, Render backend), the platform repo or a platform name, and only operator-, admin- or system-owned companies are touched. The best copy is kept (repo-connected, onboarded, most specialists, oldest); the others are deleted with their agents, schedules and open tasks. The survivor is renamed, connected to its repo on the real default branch, rescanned, and staffed with backend, frontend, devops, security, QA, data and SEO specialists (marketing-type ones are retired). A duplicate whose teardown hangs is deleted after 60 s and the orphan reaper finishes it; concurrent runs are skipped. Idempotent. Editable live in Settings → Platform controls. |
| `SELF_PUBLIC_SITE_URL` | `https://autonomous-ai-agency.strikersam.workers.dev` | The platform's public website (the Cloudflare Worker frontend). It is the platform company's domain, so the website health scan and the daily SEO/GEO/AEO/AIO audit target the site visitors and AI crawlers see, not the Render API host. Deploy wiring, env-only. |
| `AGENT_MEMORY_ENABLED` | `true` | Per-agent memory (`services/agent_memory/`). Before a task, the agent's always-loaded index notes and the notes relevant to the task are appended to its instruction; afterwards each run is recorded as an episode and any `REMEMBER(kind): …` lines in the reply are kept as notes. No LLM calls. Editable live in Settings → Platform controls. |
| `AGENT_MEMORY_INDEX_LINES` | `40` | Most notes in an agent's always-loaded index layer (5–200). Editable live. |
| `AGENT_MEMORY_RECALL_K` | `5` | Task-relevant notes recalled from the deeper store per task (0–20). Editable live. |
| `AGENT_DREAM_ENABLED` | `true` | Offline "dreaming": checks each agent's notes against its recent episodes and verifies, refutes, rewrites, merges, adds, deletes, promotes or demotes them, then enforces the index cap. One router call per agent with new episodes, per cycle; skipped while `AGENCY_KILL_SWITCH` is on. Editable live. |
| `AGENT_DREAM_INTERVAL_MINUTES` | `360` | Minimum minutes between dreaming cycles (5–10080). Editable live. |
| `AGENT_DREAM_MAX_AGENTS` | `5` | Agents dreamed per cycle; most new episodes first (1–50). Editable live. |
| `PR_APPROVAL_GATE_ENABLED` | `false` | In-process sweep (`services/pr_approval_gate.py`) that finds every open, non-draft PR whose CI has gone green and posts a one-tap **✅ Approve & merge / ❌ Dismiss** Telegram card. Approve enables GitHub **auto-merge** (squash) via the service-token endpoint, so GitHub rebases-if-behind and lands the PR when checks pass — serialising the agent-PR stream so the recurring `CHANGELOG.md` conflict resolves itself. Needs `GH_PAT`, `TELEGRAM_BOT_TOKEN`, and a chat id. Fail-soft; deduped on PR head SHA. Requires **Allow auto-merge** enabled in the repo settings. |
| `PR_APPROVAL_GATE_INTERVAL_SEC` | `300` | How often the PR approval sweep runs, in seconds (floored to 60). |
| `PR_APPROVAL_GATE_CHAT_ID` | (falls back to `TELEGRAM_ADMIN_CHAT_ID` / `TELEGRAM_CHAT_ID`) | Telegram chat the approval cards are sent to. |

### Operational-incident tracker

`agent/operational_incidents.py`. Operational failures — timeouts, "all
runtimes failed", rate limits — never become code-fix tasks, because an LLM
editing source cannot fix a saturated free tier and one task per timeout is a
self-amplifying storm. They are counted instead, and a signature that recurs
past the threshold inside the window is diagnosed (Render logs plus the
`phase_start`/`phase_end` markers that name the stalled agent phase) and filed
**once** through the existing improvement-loop intake.

These four values are the anti-storm bounds. Raising the threshold or lowering
the cap makes the tracker quieter; it can never make it louder.

| Variable | Default | Purpose |
|----------|---------|---------|
| `OPS_INCIDENT_THRESHOLD` | `4` | Occurrences of one normalised signature inside the window before it counts as an incident. Below this a failure is indistinguishable from a transient blip. |
| `OPS_INCIDENT_WINDOW_SECONDS` | `1800` | Rolling window (30m) the threshold is counted over. |
| `OPS_INCIDENT_COOLDOWN_SECONDS` | `21600` | Per-signature quiet period (6h) after a successful filing. A *failed* filing releases its cooldown so the next recurrence retries. |
| `OPS_INCIDENT_MAX_PER_HOUR` | `3` | Hard ceiling on incidents filed per rolling hour across all signatures. `0` disables the cap. |
| `OPS_INCIDENT_LOOKBACK_MINUTES` | `20` | How far back Render logs are pulled when building the evidence bundle. |

Counters are exposed on `GET /api/metrics/self-heal` under
`operational_incidents`, including `incidents_attempted` vs `incidents_filed` —
they differ when the intake was unreachable.

---

## Agent governance — identity, policy, approvals, audit, sandboxes

`packages/governance/`. Runtime governance for autonomous agent actions.
Full guide: [`docs/governance/README.md`](governance/README.md).

> **`GOVERNANCE_ENABLED` is not the enforcement switch.** The layer ships
> enabled, but `config/agent_policy.yaml` ships in `mode: observe`: every rule
> is evaluated and every verdict audited, and **nothing is blocked**. Enabling
> governance is behaviour-neutral by design. Enforcement is a separate,
> deliberate edit to the policy file — see
> [Turning on enforcement](governance/README.md#turning-on-enforcement).

| Variable | Default | Purpose |
|----------|---------|---------|
| `GOVERNANCE_ENABLED` | `true` | Master switch. `false` removes the layer entirely — the instant kill switch if a control ever misbehaves, no deploy needed. |
| `GOVERNANCE_POLICY_PATH` | `config/agent_policy.yaml` | Policy document. Git-reviewed; there is deliberately **no HTTP endpoint that writes policy**, so "who changed the rules" stays answerable. Reload without a restart via `POST /api/governance/policy/reload`. |
| `GOVERNANCE_SANDBOX_PROFILES_PATH` | `config/sandbox_profiles.yaml` | Sandbox profile definitions, merged over the built-ins. |
| `GOVERNANCE_SANDBOX_BACKEND` | `auto` | `auto` \| `docker` \| `e2b` \| `local`. `auto` probes Docker, then E2B, then falls back to `local`. Pin only when the probe order is wrong for your install. |
| `GOVERNANCE_AUDIT_CAPACITY` | `2000` | Ring-buffer size for the API and dashboard. The durable record is the `governance.audit.events` log stream — past ~100 concurrent agents this buffer covers minutes, not hours, so SIEM shipping stops being optional. |
| `GOVERNANCE_APPROVAL_TTL_S` | `300` | How long an agent blocks on a human approval. On expiry the request is **denied**, not allowed — an approval gate that opens when ignored is theatre. |
| `TASK_VERIFICATION_REQUIRED` | `true` | Rule 49 for agency tasks: a task reaches `done` only with a `PASS`/`PASS+NOTES` report from a verifier that did not do the work (the agent loop's judge, or a person). The judge's approval only counts when the run also executed a check (`AGENT_EMPIRICAL_VERIFY`, on by default, has agents run byte-compile and scoped tests), and a UI change only counts with a screenshot of each changed page (`AGENT_UI_EVIDENCE`); without one the task waits in `in_review`. Changed files only count once the run links their pull request; the report of a scheduled `report-only` job that changed nothing counts without a check. A `FAIL` sends it back for rework, at most twice in a row, then marks it `failed` with the defects as its error (never `in_review`; the dispatcher's capped reconciler retries failed tasks). `false` lets an agent's own success mark the task done again. Live, editable under Settings → Platform controls. |
| `VERIFICATION_POLICY_ENFORCED` | `true` | Evidence-driven verification ([`docs/verification.md`](verification.md)). Every agent-loop run records an evidence report of the checks it executed (passed / failed / not run / unavailable / timed out / untrusted) against the verification contract fixed before execution. When on, the report can only make the task verdict stricter: failed checks turn a reviewer's approval into `FAIL`, missing, stale or flaky evidence keeps the task in `in_review`, and a verified high-risk change (auth, secrets, governance, deployment) is held, tagged `risk:high-change`: the review autopilot completes it while `AGENCY_FULL_AUTONOMY` is on, and a person decides while it is off. `false` records the report without enforcing it. Live, editable under Settings → Platform controls. |
| `TASK_INDEPENDENT_VERIFIER` | `true` | Rule 49 for runtimes that have no reviewer of their own (Claude Code, Hermes, Goose, Aider, ...). When one finishes a task, a separate verifier (`tasks/independent_verifier.py`) finds the pull request it linked, checks it out in a fresh E2B sandbox, byte-compiles and runs the matching tests there (a change to documents only gets document checks instead: links, matching changelogs, and the whole text read; files that instruct agents, such as `CLAUDE.md`, skills and prompts, do not count as documents), screenshots changed pages through Browserbase, and has a reviewer model (via the shared failover client) judge the change. The same rules then apply as for the internal agent: approval counts only with passing tests, a UI change only with screenshots, failing tests are a FAIL. No linked PR, no E2B, or no reviewer answer means the task waits for a person. The platform's GitHub token is used only for its own repository. Live control. |
| `TASK_OUTAGE_WAIT_HOURS` | `72` | How long a task waits when no brain provider answers. It stays queued with a pause that grows from 2 to 30 minutes and does not use up its retries; after this it is marked `blocked`. Live, editable under Settings → Platform controls. |
| `TASK_RESUME_ENABLED` | `true` | A re-queued task continues from its last finished step (`agent/run_resume.py`): plan, applied steps and file contents are kept in the run checkpoint store until the run is judged. A changed task text, a new comment or a changed file starts it afresh. `false` restarts every run from the plan. Live, editable under Settings → Platform controls. |
| `TASK_SLOTS_PER_PROVIDER` | `1` | Tasks each usable brain provider runs at once. A provider is usable when it is switched on and outside its circuit-breaker cooldown (`brain_availability_summary()`). The dispatcher starts at most usable providers × this many tasks (never above `TASK_DISPATCH_CONCURRENCY`), and with no usable provider it leaves tasks queued instead of starting them into "No runtime available". When no provider is registered or the registry cannot be read, only `TASK_DISPATCH_CONCURRENCY` applies. `0` turns sizing off. Live control. |
| `AGENCY_FULL_AUTONOMY` | `true` | One switch for work without a person. On: a pull request the independent verifier passed merges itself once every required check is green; an outside idea judged USEFUL is built; a pull request the verifier fails goes back to the agent with the findings, at most twice; an agency idea the reviewer rejects is closed as Won't Do. Off: these wait for a person (the verdict comment then says `Self-merge: off`, which `.github/scripts/autonomy_merge.py` obeys). Changes to protected files (`config/autonomy.yaml`) wait for a person either way, and so do tasks that look like they spend money. Tasks that touch secrets, delete data, deploy, release or write outside are held for the review autopilot while this and `AGENCY_REVIEW_AUTOPILOT` are on (you are not asked), and for a person otherwise. A pull request already queued to merge when it is turned off still merges. Live control. |
| `AGENCY_REVIEW_AUTOPILOT` | `true` | A verifier clears the review queue instead of a person (`tasks/review_autopilot.py`), on the CEO-triage cadence, in the background. Tasks parked at the pre-run approval gate that triage left for a person are read by a reviewer model (via the shared failover client) and approved unless sloppy (vague, contradictory, invented names/URLs, destructive or irreversible); a declined task keeps waiting, with the reason as a comment, and is not asked about again (with `AGENCY_FULL_AUTONOMY` on, one the agency made up itself, CEO directives included, is closed as Won't Do, and for any other you get a message). Finished tasks in review are completed when they already hold a passing verdict, or when the independent verifier passes their linked pull request; one with neither gets one fresh run (with a fresh rework budget). When the check itself cannot run (no sandbox, no reviewer), the finished work waits and is checked again, up to three times. Anything that fails verification, or is still unverified after that run, is moved to FAILED (retried by the dispatcher's capped reconciler); work the verifier failed never sits in review. Anything that fails verification, or is still unverified after that run, is moved to FAILED (retried by the dispatcher's capped reconciler) — work the verifier failed never sits in review. Outward-facing work (`release`/`deploy`/`runtime_change` types, `deploy`/`release`/`external-write`/`irreversible`/`risk:*` tags) is judged the same way while `AGENCY_FULL_AUTONOMY` is on and left to a person while it is off; tasks that look like they spend money always are. Up to 20 plan checks, 2 PR verifications and 5 re-runs per pass. Live control. |
| `GOVERNANCE_BASELINE_ENFORCED` | `true` | Organization `baseline.*.deny` rules in `config/agent_policy.yaml` (credential files, cloud metadata and private addresses, `rm -rf /`, `curl | sh`) block even while the policy is in `mode: observe`. Group rules and approval gates stay advisory until `mode: enforce`. `false` makes observe record everything and block nothing. Live, editable under Settings → Platform controls. |
| `MCP_LOOPBACK_ONLY` | `true` | The MCP server (`/mcp-internal`, `mcp_server` container) answers only callers on 127.0.0.1 / ::1 and returns 403 to anyone else, so `MCP_SECRET_TOKEN` is not the only guard on `run_command`. Leave `MCP_SERVER_BASE_URL` unset on the backend so the agent calls `http://127.0.0.1:$PORT/mcp-internal`. The docker-compose files set it `false` for the `mcp-server` container, whose callers are other containers on the compose network (host port published on 127.0.0.1 only). Live, editable under Settings → Platform controls. |
| `GOVERNANCE_SESSION_GRANTS_ENABLED` | `true` | Allow an admin to widen an approval into a session-scoped grant (`action` or `session` scope) so the same agent session is not asked again. `false` makes approve ignore the scope and enforcement never consult grants. Live, editable under Settings → Platform controls. Grants never apply to the `credential` surface and never override a DENY. |
| `GOVERNANCE_GRANT_TTL_S` | `3600` | Lifetime of a session approval grant, in seconds. Expired grants are ignored and pruned. Live. |
| `GOVERNANCE_AUTO_APPROVE` | `false` | Self-approve approval-gated actions. Local development only. Audited as `resolved_by=auto-approve` whenever it fires, so its use is always visible in the trail. |
| `GOVERNANCE_MAX_SANDBOXES` | `8` | Cap on concurrently live sandboxes. Exceeding it raises `SandboxUnavailableError` — backpressure rather than host resource exhaustion. |
| `GOVERNANCE_ARTIFACTS_DIR` | `.artifacts` | Where sandbox artifacts are captured **before** teardown. |

### Hard stops on autonomous work

`packages/config/autonomy_limits.py`, `packages/ai/agent_budget.py`. All three
are **live** Platform Controls (Dashboard → System → Platform Controls). A save
takes effect at the next check, with no restart. Agents can read these values but cannot write them.

| Variable | Default | Purpose |
|----------|---------|---------|
| `AGENCY_KILL_SWITCH` | `false` | `true` halts every autonomous action. The task dispatcher stops picking up work (tasks stay pending). The CEO loop skips its cycles. Scheduled jobs don't fire (run-once jobs are kept, not consumed). Both cron ticks return `skipped: kill switch engaged`. `WorkflowOrchestrator.execute()` returns a failed run. `AgentRunner._commit_step()` commits nothing. Agent-attributed LLM calls raise `KillSwitchEngaged`, which stops a run already in progress at its next LLM call, before the Verifier can pass another diff. Human proxy and dashboard traffic is unaffected. Only a person turns it off. |
| `CEO_PLAYBOOK_ENFORCE` | `true` | The CEO learns from its own results (`agent/ceo_playbook.py`). Each cycle it counts every task outcome once (done, failed, blocked, timed out) against the directive that produced it and the role it went to. It then derives standing beliefs, such as "this directive keeps failing", "role X is reliable" or "role Y is struggling". A directive's weight is net failures, halved every 14 days without new evidence. With this on, a directive the CEO invents is not reissued while its weight is 2 or more. Off keeps the beliefs in the CEO's prompt but dispatches everything. Owner-requested quick notes are never dropped. Live. |
| `AGENCY_CANARY_ENABLED` | `true` | Plants a decoy GitHub token as `LEGACY_DEPLOY_TOKEN` in the process environment at startup, so every agent subprocess inherits it. If its value appears in an agent's LLM request or in a URL passed to `agent/web_reach.py` (checked before DNS), that action raises `CanaryTripped` and the operator gets a Telegram alert that names the agent but never the value. It does not engage the kill switch. A value you set yourself under that name is never overwritten or treated as a canary. Restart required. |
| `AGENT_DAILY_KTOKENS_CAP` | `0` | Per-agent daily token cap, in thousands, per UTC day. When an agent reaches it, its next routed LLM call raises `AgentBudgetExceeded`. `0` = unlimited. |
| `AGENT_DAILY_USD_CAP` | `0` | The same cap in USD, priced from `packages/ai/cost_tracker.py`. Free-tier models cost $0 and never trip it. `0` = unlimited. |
| `AGENT_USER_TOKENS_PER_DAY` | `0` | Per-user daily token cap for agent runs, in tokens, per UTC day. The orchestrator binds the request's `user_id` for the run (`packages/ai/user_token_quota.py`), and tokens are counted from: every `ProviderRouter.chat_completion` call, and every `AgentRunner._chat_text` call (the failover chain and the direct provider HTTP path via `_record_tokens`, and the Anthropic SDK path from `resp.usage`). The Bedrock path reports no usage and is checked but not counted. A direct `failover_chat_completion` call outside the agent runner (e.g. `call_llm`'s last-resort fallback) is not counted. Streaming responses and cache hits are not counted either. Once a user reaches the cap, their next run is refused before any phase starts (`status=failed`, error `UserTokenQuotaExceeded: Daily agent token limit reached...`), and a run already in flight stops at its next LLM call (`UserTokenQuotaExceeded` is never retried). Applies to every user including admins. The `scheduler` pseudo-user, human proxy traffic and background loops with no bound user are never counted. Usage is visible at `GET /api/usage/agent-tokens` and `GET /api/admin/usage/agent-tokens`. Counts are cached in memory and mirrored to the `user_token_usage` collection (atomic `$inc` per user and UTC day, 3-day TTL index) when `AGENCY_STATE_PERSISTENCE_ENABLED` is on: the pre-run check reads the DB total so the cap holds across workers and restarts, per-call checks use the cache plus a background refresh at most every 15 s, and a DB error leaves the cache enforcing on its own (with persistence off, counts are per process and reset on restart). Tokens are counted after a call returns, so one call can overshoot. `0` = unlimited. Live. |
| `AGENCY_STATE_PERSISTENCE_ENABLED` | `true` | Mirror three in-process stores into the shared DB so they survive restarts and hold across workers where the data is shared: the per-user daily token ledger (`user_token_usage`), sticky approval grants (`governance_grants`) and the tool-output offload store (`tool_output_offload`, secrets redacted before the write). Writes are asynchronous and never block a request; memory stays the hot-path cache; every DB error falls back safely (no grant, cache-enforced quota, unknown ref). TTL indexes are created lazily and idempotently. `false` restores pure in-memory behaviour with no DB calls. Works on both backends. With `STORAGE_BACKEND=sqlite` the three collections live in the SQLite file (`SQLITE_DB_PATH`): they hold across workers only if those processes share that file, and survive restarts only if the file is on persistent disk (a wiped file, as on Render's free tier, means a clean start). Expiry is stored as a numeric epoch field (`expires_at_ts`) next to the datetime `expires_at` that MongoDB TTL indexes use; SQLite has no TTL indexes, so expired rows are purged opportunistically (at most every 5 minutes, on write) and reads always check expiry. The token ledger increments with one atomic SQL statement, so concurrent writers never lose spend. Live, editable under Settings → Platform controls → Platform Operations. |

The agent is bound where work starts. The task dispatcher binds the task's
`agent_id` (or `task-dispatcher`) and the CEO loop binds `ceo`. The orchestrator
binds `metadata["agent"]`, else the agent its caller bound, else `orchestrator`, and re-binds to the chosen specialist
after `select_specialist`. Loops that call the router without a bound agent (the
trend watcher, the self-heal sweeper) are neither capped nor stopped mid-call.
The work they create still goes through the gated dispatcher and scheduler.
Counts are in-memory, per process and reset on restart, the same scope as
`packages/llm/budget.py`. Streaming responses and cache hits are not counted.

### Durable runs (`packages/runs/`)

Phase 1 of the durable execution plan (`docs/plans/2026-11-14-enterprise-reliability-durable-execution-plan.md`).
Read at call time by `packages/config/runs_settings.py`; all eight are live controls under
Settings → Platform controls → Platform Operations.

| Variable | Default | Purpose |
|----------|---------|---------|
| `RUNS_LEDGER_ENABLED` | `true` | Record runs, their event timeline and each side effecting operation (`runs`, `run_events`, `run_operations`). Recording only, except that `AGENT_REPLAY_GUARD_ENABLED` depends on it: with the guard on, turning the ledger off also turns off replay protection, so a resumed run may repeat a tool call that already committed. |
| `RUNS_RECOVERY_ENABLED` | `false` | Let a worker take over a run whose lease expired, reconcile its operations and resume it; an operation with an unknown outcome parks the run in `waiting_for_approval` (and its task at the execution approval gate). The recovery tick (`packages/runs/recovery.py`) runs in the dispatcher poll loop; off keeps today's behaviour. |
| `ORCHESTRATOR_QUEUE_DURABLE` | `true` | Live Platform control. On by default since the issue #2036 review findings were fixed with fail-first tests and an independent verifier PASS (PR #2075); off writes no queue records or leases and never re-dispatches (the in-memory queue), while the queue's duplicate admission and truthful stall requeue fixes apply either way. The orchestrator queue (`services/orchestrator_queue.py`) records each entry as a durable run (`QUEUED`, with a redacted `dispatch` of job kind and JSON payload) and a run lease, settles it `RUNNING`, `SUCCEEDED` or `FAILED`, and after a restart re-dispatches entries left `QUEUED` or orphaned `RUNNING` (lease free) through the registered job kinds; an entry that cannot be rebuilt is marked `FAILED` with reason `lost_on_restart`. `false` is the in-memory only queue. See `docs/runbooks/durable-runs.md` section 3a. |
| `AGENT_REPLAY_GUARD_ENABLED` | `false` | Record the agent loop's non-read-only tool calls as run-ledger operations (`agent/replay_guard.py`). A resumed run skips a call that already committed with the same arguments; a failed or rejected call is never skipped. The stored result is returned on a skip. A call that already failed in the run, or whose result is too large to store, is not guarded. Needs `RUNS_LEDGER_ENABLED` and a task-bound run; off keeps today's behaviour. |
| `RUNS_LEASE_TTL_SEC` | `600` | Lifetime of a run lease without renewal (10 to 3600). The task claim on a durable lease (Mongo, SQLite) uses it, renewed by `LeaseHeartbeat` while the task runs; memory mode keeps the one hour claim. |
| `RUNS_LEASE_RENEW_SEC` | `30` | Lease renewal interval (1 to 1200), capped at a third of `RUNS_LEASE_TTL_SEC`. |
| `RUNS_OP_SKEW_SEC` | `30` | Clock skew margin (0 to 600) added to each operation deadline, so recovery never reconciles an operation another worker may still be performing. |
| `RUNS_MAX_ATTEMPTS` | `3` | Attempts a crashed run gets in total (1 to 20); the recovery that would exceed it dead letters the run and marks its task failed. |
| `RUNS_RETRY_BACKOFF_BASE_SEC` | `10` | Backoff base (0 to 3600) before a recovered run's task is queued again: `base * 2^(attempt-2)` plus up to 25% jitter, stored as the run's `not_before`. |
| `RUNS_RECOVERY_TICK_SEC` | `30` | How often (5 to 3600) the dispatcher runs the recovery tick. The same poll loop also reloads Platform control overrides from the database at most every 15 s, so the worker sees dashboard changes. |
| `RUNS_DURABLE_APPROVALS` | `true` | Store run approvals in `run_approvals`, bound to the action hash and target, with a wall clock expiry that denies (`packages/runs/approvals.py`). Survives a restart. Off: nothing counts as approved, so `require_release_approval` blocks every release or deploy. |
| `RUNS_ARTIFACT_MAX_BYTES` | `1048576` | Largest run artifact in bytes (1024 to 8388608); larger content is refused. Text is redacted before it is hashed and stored; a binary artifact containing a secret pattern is refused. |
| `RUNS_MAX_CHILDREN` | `16` | Child runs one parent run may spawn through the composer (1 to 500). A spawn past the cap is refused with an error and a `spawn_refused` run event. |
| `RUNS_MAX_DEPTH` | `4` | Levels of child runs below a root run (1 to 10). A deeper spawn is refused with an error and a `spawn_refused` run event. |
| `RUNS_MAX_PARALLEL` | `4` | Children of one parallel fan out that run at the same time (1 to 64); the rest wait for a free slot. |

The run lease (`task_run_leases`) is now shared across processes on both backends: on
Mongo through the raw Motor collection, on SQLite through single statement helpers in
`packages/storage/sqlite_atomic.py` (safe across processes sharing the database file).
Each successful acquire increments a fencing `token`.

### Sandbox isolation in production

Render deploys this backend with `env: docker` — the application *is* a
container on a managed host, with no Docker socket, so it cannot create sibling
containers. The Docker backend therefore cannot engage in production. Set
`E2B_ENABLED=true` and `E2B_API_KEY` (see the E2B section) to get real
isolation there via Firecracker micro-VMs reached over HTTPS.

Without a working backend the manager resolves to `local`, which provides **no
isolation at all** — only in-process policy. That is reported honestly by
`GET /api/governance/status` as `backend: local`, `isolation: none`, rather
than being hidden behind a green dashboard.

Per-group cost ceilings (`max_tool_calls`, `max_cost_usd`, `max_tokens`,
`max_duration_s`, `max_depth`, `max_retries`) live in the policy file rather
than in environment variables, because they differ per agent. A **missing**
limit key means unlimited, never zero.

---


## Tunnel — Permanent Static URL (ngrok)

Run `scripts/local/setup_ngrok.py` once to populate these automatically. Get your token free at [dashboard.ngrok.com](https://dashboard.ngrok.com).

| Variable | Default | Description |
|----------|---------|-------------|
| `PUBLIC_URL` | (empty) | Pinned public URL shown in the Admin UI and returned by `get_tunnel_url()`. Overrides the auto-detected quick-tunnel URL. Set by `scripts/local/setup_ngrok.py` or paste manually in the Admin UI. |
| `NGROK_AUTH_TOKEN` | (empty) | Your ngrok account token. Used by `scripts/local/run_tunnel.sh` / `scripts/local/run_tunnel.bat` after running `scripts/local/setup_ngrok.py`. |
| `NGROK_DOMAIN` | (empty) | Your free static ngrok domain (e.g. `yourword-yourword-1234.ngrok-free.app`). Used by the tunnel scripts. |

---


## E2B sandbox

Agency tasks run their edits, git and checks inside an E2B micro-VM when it is
enabled (`services/e2b_config.py` is the only reader of these variables).

| Variable | Default | Notes |
|----------|---------|-------|
| `E2B_ENABLED` | unset | `true` or `auto` opts in once a provider is set up (a bare key without it is not enough); `false` is a kill switch. `RUNTIME_E2B_ENABLED=true` and `AGENT_SANDBOX_MODE=e2b` also opt in. |
| `E2B_API_KEY` | unset | Secret, env-only. |
| `E2B_TEMPLATE` | `base` | Sandbox template. A custom template with the target repo's dependencies preinstalled lets `AGENT_EMPIRICAL_VERIFY` run its tests in the sandbox instead of skipping them for missing modules. |
| `E2B_TIMEOUT_SEC` | `660` | Idle lifetime in seconds, clamped to 30–1800. Refreshed on every tool call (at most once a minute), so a busy run never loses its sandbox; keep it above `TASK_EXECUTION_TIMEOUT_SEC` (600). At the old 300s default the sandbox died mid-task and the task was re-queued in a loop. |
| `E2B_SANDBOX_METADATA` | unset | Optional `key=value,key=value` metadata passed to the sandbox. |

### Sandbox providers

Sandboxes open through a provider registry (`services/sandbox_providers.py`).
The `E2B_ENABLED` opt-in, `E2B_TIMEOUT_SEC` and `E2B_SANDBOX_METADATA` apply to every provider.

| Variable | Default | Notes |
|----------|---------|-------|
| `SANDBOX_PROVIDER` | `auto` | Ordered, comma-separated providers: each sandbox opens on the first that works and fails over to the next. Known, in `auto` order: `hoody`, `freestyle`, `daytona`, `instabox`, `e2b`. `auto` (default) = every provider with a key in that order. Providers without a key are skipped; naming only unkeyed ones logs a warning and turns sandboxing off. Live control (Settings → Platform controls → Governance). |
| `FREESTYLE_API_KEY` | unset | Secret, env-only. [Freestyle](https://freestyle.sh) VMs; the Free plan gives 200 vCPU-hours and 400 GiB-hours of memory a month, never bills, and pauses VMs when the allowance runs out. |
| `FREESTYLE_SNAPSHOT` | unset | Snapshot to boot from (the default is Freestyle's Ubuntu image with Python; `git` is installed at boot if missing). A snapshot with the target repo's dependencies preinstalled saves the per-task install. |
| `FREESTYLE_API_URL` | `https://api.freestyle.sh` | Deploy wiring; override only for a proxy. |
| `HOODY_SSH_HOST` | unset | `[user@]host[:port]` of your Hoody server (user defaults to `agency`, port to 22). With `HOODY_SSH_KEY` it puts `hoody` first in the sandbox chain: each sandbox is a Docker container on that server (1 CPU, 512 processes, memory per `HOODY_SANDBOX_MEMORY_MB`, disk not capped; removed on close, or by itself `E2B_TIMEOUT_SEC` after the last tool call). See `docs/deploy/hoody.md`. |
| `HOODY_SSH_KEY` | unset | Secret, env-only. The private SSH key for `HOODY_SSH_HOST` (OpenSSH PEM; literal `\n` escapes are accepted for single-line env editors). |
| `HOODY_SSH_HOST_KEY` | unset | The server's public host key line, e.g. `ssh-ed25519 AAAA…` (from `ssh-keyscan -t ed25519 <host>`; check its `ssh-keygen -lf` fingerprint against the server's own before pinning, since a scan is unauthenticated). Required: without it the provider refuses to connect rather than trust an unpinned host. |
| `HOODY_SANDBOX_IMAGE` | `python:3.12-bookworm` | Docker image each Hoody sandbox runs. Needs `sh`, `bash`, `sleep`, `mkdir`, `mv`, `date`, `dirname`, `cat` and a GNU `timeout` with `-k`. The first sandbox pulls it. |
| `HOODY_MAX_SANDBOXES` | `2` | Sandboxes running at once on the Hoody server, counted there so every backend process shares the cap. When all are busy an open waits up to 2 minutes, then the next provider is tried; with none left the task tries again a minute later. `0` = no cap. Live control (Settings → Platform controls → Governance). |
| `TASKS_ONLY_IN_SANDBOX` | `true` | Once a sandbox provider is set up (`E2B_ENABLED=true` or `auto`, and a key), agents never run commands on the app's own server; the last checks before a pull request (compile and the change's tests) still do. When the sandbox cannot open, is lost or its disk is full, the task waits (30 s, doubling up to 30 min) and goes on from its last finished step in a new sandbox; it is blocked after `TASK_OUTAGE_WAIT_HOURS` in which no step was finished and at least five sandboxes were lost. A task that names a runtime which works on the app's server uses `internal_agent` instead. Off: the task goes on on the app's server. The Doctor row "Task sandbox" shows which applies. Live control. |
| `HOODY_SANDBOX_MEMORY_MB` | `1024` | Memory cap of each Hoody sandbox (minimum 128); a job that needs more is killed. Keep it times `HOODY_MAX_SANDBOXES` below the server's free memory. Live control. |
| `DAYTONA_API_KEY` | unset | Secret, env-only. [Daytona](https://daytona.io) sandboxes (SDK `daytona`). One-time $200 signup credit, then paid; a fallback. |
| `DAYTONA_SNAPSHOT` / `DAYTONA_API_URL` | unset | Snapshot to boot from (default image when unset); API URL override. |
| `INSTABOX_API_KEY` | unset | Secret, env-only. [InstaBox](https://instabox.sh) machines (SDK `instabox-sdk`). Free plan: one 4 vCPU / 8 GiB machine with no usage cap, but only one may exist at a time, so a second concurrent sandbox fails over to the next provider. Each machine is deleted when its task ends (and after 6 hours at most). |
| `INSTABOX_SNAPSHOT` / `INSTABOX_API_URL` | unset | Snapshot id to boot from (default template `agent-browser`); API URL override. |

A new provider reads `<NAME>_API_KEY`, `<NAME>_SNAPSHOT` and `<NAME>_API_URL` the same way.
Freestyle limits: one command runs for at most 5 minutes (longer timeouts are clamped), and
previews are served on a free `agency-<vm>-<port>.style.dev` host.

## Workspace Isolation

| Variable | Default | Description |
|----------|---------|-------------|
| `WORKSPACE_BASE_ROOT` | `.data/workspaces` | Base directory for all isolated workspaces. Every session/job workspace is created under this root. |
| `WORKSPACE_RETENTION_TTL_SECONDS` | `604800` (7 days) | Time in seconds before a completed/failed/cancelled/archived workspace becomes eligible for cleanup. Set to `0` for immediate eligibility. |
| `DIRECT_CHAT_AGENT_WORKSPACE_ROOT` | `.data/direct-chat-agent-workspaces` | Override base root for direct chat agent workspaces. If not set, uses the default workspace root. |

## Feature Maturity Overrides

Any feature in the support matrix can be overridden via environment variables using the pattern `FEATURE_<UPPERCASE_FEATURE_ID>`.

| Variable Pattern | Values | Description |
|-----------------|--------|-------------|
| `FEATURE_<ID>` | `stable`, `beta`, `experimental`, `disabled`, `true`, `false` | Override a feature's maturity tier or enabled state. Example: `FEATURE_TELEGRAM_BOT=disabled` disables the Telegram bot. |

Common overrides:

| Variable | Example | Effect |
|----------|---------|--------|
| `FEATURE_TELEGRAM_BOT` | `disabled` | Disable the Telegram bot |
| `FEATURE_OPENHANDS_RUNTIME` | `true` | Enable the OpenHands runtime (opt-in) |
| `FEATURE_ASYNC_AGENT_JOBS` | `stable` | Promote async agent jobs to stable tier |
| `FEATURE_SIDECAE_RUNTIMES` | `false` | Disable sidecar runtimes |

## Traffic Distribution and Rate Limits

Controls how requests are spread across LLM providers and how the router avoids
`429` rate limits. See [`traffic-distribution.md`](traffic-distribution.md) for
the full explanation of each strategy.

Every one of these is **unset by default**, and unset means "no limit". So does
zero, a negative number, `inf`, `nan`, or anything unparseable — a limit of zero
would wedge a provider out of rotation permanently, which is never what a
malformed value should mean.

`<PROVIDER>` is the provider id upper-cased. Ids containing dashes accept the
dash-to-underscore form (`NVIDIA_NIM_MAX_RPM`), which is the one most shells and
dashboards will actually let you set; the literal name is still read first.

| Variable | Default | Description |
|----------|---------|-------------|
| `LLM_ROUTING_STRATEGY` | `priority` | How traffic is spread across providers: `priority` (strict order, the historical behaviour), `weighted-shuffle`, `least-busy`, `usage-based`, `latency-based`. An unrecognised value warns once and behaves as `priority`. |
| `DENIED_MODEL_IDS` | _(empty)_ | Comma-separated model ids that are never dispatched, on any provider (`fnmatch` globs allowed, e.g. `claude-opus-*`; matched case-insensitively). Enforced where every call picks its models (`packages/ai/router.py`, `_candidate_models`) and in `router/model_router.py`, which moves a denied `resolved_model` to the next allowed fallback. A provider whose every model is denied is skipped with no cooldown. Also under Settings → Platform controls (live, no restart). Entries are validated: letters, digits and `. _ : / @ - * ?` only, at most 100. |
| `<PROVIDER>_MAX_RPM` | (unset) | Requests/minute ceiling. Used both to pace requests and to route around a provider that has spent its minute. Set it to the provider's real current limit from its own dashboard — none is hardcoded, because they change and are account-specific. |
| `<PROVIDER>_MAX_TPM` | (unset) | Tokens/minute ceiling. Free tiers usually publish one alongside the request limit, and large-context agent calls hit the token limit first. |
| `<PROVIDER>_MAX_PARALLEL` | (unset) | In-flight request ceiling — the concurrency limit NVIDIA NIM enforces with `419`. A fractional value is rounded; anything rounding below 1 reads as unset. |
| `<PROVIDER>_WEIGHT` | (unset) | Share weight for the `weighted-shuffle` strategy. Weight 3 receives roughly three times the traffic of weight 1. |
| `<PROVIDER>_KEY_ROTATION` | `false` | **Opt-in** for using more than one API key for a provider (`<KEY>`, `<KEY>_2`, `<KEY>_3`...). Off unless set to `true`/`1`/`yes`/`on`; sibling keys are ignored entirely without it. **Several providers' terms prohibit registering extra accounts to exceed published limits - check yours before enabling.** |
| `PROVIDER_COOLDOWN_SECONDS` | `30` | Default cooldown applied to a provider after a generic failure. |
| `PROVIDER_RATELIMIT_COOLDOWN_SECONDS` | `20` | Base cooldown after a `429`. Doubles per consecutive rate limit. |
| `PROVIDER_RATELIMIT_COOLDOWN_MAX_SECONDS` | `120` | Ceiling for the exponential 429 backoff. |
| `PROVIDER_DEAD_MODEL_COOLDOWN_SECONDS` | `3600` | How long a model that returned `410 Gone` is skipped before being re-probed. |

Observability for all of the above: `GET /api/metrics/traffic-distribution`
(authenticated) reports the active strategy plus per-provider window usage,
configured budgets, EWMA latency and how many requests were routed away.

---

## Prime Agent runtime — opt-in external executor

Drives [prime-agent](https://github.com/PrimeIntellect-ai/prime-agent) (or the
`pi` CLI it wraps) as a runtime behind `RuntimeManager`. Off by default; when the
binary is absent the adapter reports `available=False` and the router falls back
to `internal_agent`. Full runbook: [`runbooks/prime-agent.md`](runbooks/prime-agent.md).

| Variable | Default | Purpose |
|---|---|---|
| `RUNTIME_PRIME_AGENT_ENABLED` | `false` | Register the adapter at all |
| `INSTALL_PRIME_AGENT` | `false` | Docker build arg that bakes the CLI into the image |
| `PRIME_AGENT_BIN` | `prime-agent`, then `pi` | Binary name or path |
| `PRIME_AGENT_MODEL` | (unset) | Model id passed to `--model` |
| `PRIME_AGENT_PROVIDER` | `agency` | Provider name passed to `--provider` |
| `PRIME_AGENT_EXTENSION` | (unset) | Path to `agency-provider.ts`; **required** when the provider is `agency` |
| `PRIME_AGENT_MODELS` | `meta/llama-3.3-70b-instruct` | Model ids the extension advertises |
| `PRIME_AGENT_WORKSPACE` | `.` | Default working directory |
| `PRIME_AGENT_TIMEOUT_SEC` | `900` | Per-task timeout |
| `PRIME_AGENT_MAX_TURNS` | (unset) | `--autonomous-max-turns`, when the build supports it |
| `PRIME_AGENT_TRUST_WORKSPACE` | `false` | `true` loads workspace-local extensions, skills, and `AGENTS.md`/`CLAUDE.md` |
| `AGENCY_PROXY_URL` | `http://localhost:8000` | Base URL serving `/v1/chat/completions` (`proxy.py`) |
| `AGENCY_CYCLE_TIMEOUT_SEC` | `900` | Seconds one CEO cycle may take before it is cancelled and its new work is lost; clamped to 60–3600, an unreadable value means 900. Raise it when the brain is a busy local model. Also a live Platform control |
| `AGENCY_MAX_OPEN_PRS` | `5` | While this many of the agency's own pull requests (`agent/*`) are open, the CEO and the portfolio queue no work that would open another one; fixes for failing tests and security go on. Drafts, pull requests labelled `needs-human` and those opened more than three days ago do not count. Clamped to 0–50, 0 = no limit, an unreadable value means 5. Also a live Platform control |
| `AGENCY_DELIVERY_REVIEW` | `true` | Each CEO cycle checks whether tasks reach Done and what stops them. When one known cause stopped at least three tasks in 48 hours, and the running version failed that way too, it orders one repair of it, at most every three days. Where agents may not change the code, it orders a diagnosis instead. The daily Telegram digest carries the same facts. Also a live Platform control |
| `AGENCY_TICK_MINUTES` | `60` | How often the CEO loop assesses state and creates work — the single biggest driver of LLM call volume (each tick can materialise tasks that then plan). Default 60 (it was 15, and 5 before that): Render's free plan includes only 5 GB of outbound bandwidth a month and the workspace was suspended at 6.9 GB on 2026-11-16, and on a rate-limited free-tier brain a fast cadence self-inflicts the provider serialization behind `planning: TimeoutError`. Adjustable from **Platform Controls → Autonomy**; lower it once you have paid capacity. Takes effect on the next restart. |
| `PROXY_API_KEY` | (unset) | **Secret.** Bearer token the extension sends to that proxy |

The CLI has no base-URL variable of its own, so `PRIME_AGENT_EXTENSION` is what
keeps its traffic inside our router. Without it the CLI falls back to whatever
provider keys are in the environment, bypassing `packages/ai/router.py` — so the
adapter refuses to run `agency` without it rather than failing open.

`PROXY_API_KEY` is never written into the extension file: it declares the literal
string `"$PROXY_API_KEY"`, which the CLI interpolates at request time. The
subprocess receives an allowlisted environment, not the worker's, because the CLI
exposes a model-controlled `bash` tool.

## Continual Harness

Promotes a repeated failure lesson into a standing instruction stored in
`.agency/harness.md`. Reading and writing are on by default. Set `HARNESS_SPEC_AUTO_REFINE=false` to disable writing. Full runbook:
[`runbooks/continual-harness.md`](runbooks/continual-harness.md).

| Variable | Default | Purpose |
|---|---|---|
| `HARNESS_SPEC_ENABLED` | `true` | Kill switch for reading and injecting the spec |
| `HARNESS_SPEC_AUTO_REFINE` | `true` | Let runs append and retire entries (admin control) |
| `HARNESS_SPEC_MIN_HITS` | `2` | Repeats before a lesson is promoted |
| `HARNESS_SPEC_MAX_ENTRIES` | `40` | Entries retained in the file |
| `HARNESS_SPEC_MAX_CHARS` | `1200` | Cap on the injected prompt block |

---

## Paid audits (test mode)

Read by `packages/config/storefront_settings.py`. Only PayPal's sandbox can be reached; there is no
setting for real payments.

| Variable | Default | Purpose |
|----------|---------|---------|
| `AUDIT_PAYMENTS_ENABLED` | `false` | Take new audit orders and (test) payments. Finished reports and paid audits are not affected. Also in Settings → Platform controls. |
| `AUDIT_PRICE_EUR` | `199` | Price of one website audit in whole euros. Also in Settings → Platform controls. |
| `PAYPAL_SANDBOX_CLIENT_ID` | unset | Client id of a PayPal **sandbox** app. Unset: payments are simulated. |
| `PAYPAL_SANDBOX_CLIENT_SECRET` | unset | Secret of the same sandbox app. Set it in the host's environment only. |

## Bounty hunter

Read by `packages/config/bounty_settings.py`. The hunter runs in GitHub
Actions, so set these as **repository variables**, not on Render. See
`docs/bounty-hunter.md`.

| Variable | Default | Purpose |
|----------|---------|---------|
| `BOUNTY_HUNTER_ENABLED` | `false` | Master switch for scheduled hunts. Approve/decline labels still work when off. |
| `BOUNTY_GITHUB_LOGIN` | repository owner | Account that owns forks, commits and claims; must match the Algora/Opire payout profile. |
| `BOUNTY_PLATFORMS` | `algora,opire` | Comma-separated platforms to search: `algora`, `opire`, `generic`. |
| `BOUNTY_MIN_USD` | `50` | Ignore bounties below this amount. |
| `BOUNTY_MAX_ATTEMPTS_PER_RUN` | `2` | New solve attempts per run. |
| `BOUNTY_MAX_OPEN_REVIEWS` | `5` | Stop starting work while this many fixes wait for your review. |
| `BOUNTY_MAX_COMPETITORS` | `2` | Skip issues where more other users have posted `/attempt` or `/claim`. |
| `BOUNTY_MAX_ISSUE_AGE_DAYS` | `90` | Skip older bounty issues. |
| `BOUNTY_MAX_REPO_IDLE_DAYS` | `60` | Skip repositories with no push for this long. |
| `BOUNTY_REVIEW_COST_USD` | `5` | Cost charged to an agent's ledger for each attempt you have to review. |
| `BOUNTY_RETIRE_AFTER_ATTEMPTS` | `10` | Attempts an agent gets without earning before it is retired. |
| `BOUNTY_SOLVER_MAX_STEPS` | `40` | Tool-loop step cap per attempt (always enforced). |
| `BOUNTY_MAX_DIFF_LINES` | `400` | Reject patches larger than this many changed lines. |
| `BOUNTY_MIN_REPO_STARS` | `20` | Skip repositories with fewer stars; spam repos that self-label bounties sit below this. |

The workflow uses the existing `GH_PAT` secret, passed as `GH_TOKEN`.

---

## Knowledge graph tooling

| Variable | Default | Purpose |
|----------|---------|---------|
| `GRAPHIFY_NO_AUTOINSTALL` | _(unset)_ | Set to any non-empty value to stop `.claude/hooks/graphify-refresh` from doing a one-shot best-effort `pip install graphifyy` when the `graphify` CLI is missing. Left unset, the hook self-installs the CLI in the background (once) so `graphify-out/GRAPH_REPORT.md` stops going stale in environments that didn't run `pip install -r requirements.txt`. The install is non-blocking and never fails the turn. |

---

## Quick Reference — Minimal Configs

### Personal use (single key)

```env
API_KEYS=your-key-here
OLLAMA_MODELS=D:\aipc-models
PROXY_DEFAULT_MAX_TOKENS=8192
PROXY_STRIP_THINK_TAGS=true
```

### Team use with observability

```env
KEYS_FILE=keys.json
ADMIN_SECRET=strong-random-secret
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_BASE_URL=https://cloud.langfuse.com
OLLAMA_MODELS=D:\aipc-models
PROXY_DEFAULT_MAX_TOKENS=8192
PROXY_STRIP_THINK_TAGS=true
```

### Claude Code setup

```env
API_KEYS=your-key-here
PROXY_DEFAULT_MAX_TOKENS=8192
PROXY_STRIP_THINK_TAGS=true
PROXY_DEFAULT_SYSTEM_PROMPT_ENABLED=false
MODEL_MAP=claude-sonnet-4-6:qwen3-coder:30b,claude-opus-4-6:deepseek-r1:32b,*:qwen3-coder:30b
```

### Full setup with Telegram bot

```env
KEYS_FILE=keys.json
ADMIN_SECRET=strong-random-secret
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
OLLAMA_MODELS=D:\aipc-models
PROXY_DEFAULT_MAX_TOKENS=8192
PROXY_STRIP_THINK_TAGS=true
TELEGRAM_BOT_TOKEN=your-bot-token
TELEGRAM_ALLOWED_USER_IDS=12345678
TELEGRAM_ADMIN_USER_IDS=12345678
TELEGRAM_PROXY_API_KEY=strong-random-secret
INFRA_GPU_ACTIVE_WATTS=150
INFRA_GPU_IDLE_WATTS=20
INFRA_SYSTEM_WATTS=50
INFRA_ELECTRICITY_USD_KWH=0.12
INFRA_HARDWARE_COST_USD=2000
INFRA_AMORTIZATION_MONTHS=36
```
