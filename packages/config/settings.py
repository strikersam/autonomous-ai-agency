"""packages/config/settings.py — typed configuration.

This is the ONLY module in the entire codebase that reads environment variables.
Every other module imports `from packages.config import settings` and accesses
typed attributes. This centralizes all configuration in one place.

Usage:
    from packages.config import settings
    if settings.nvidia_api_key:
        ...
"""
from __future__ import annotations

import math
import os
from functools import lru_cache


def _env_int(name: str, default: int) -> int:
    """Read an int env var, falling back to *default* on a missing/bad value.

    Never raises: a typo in an operator-set interval must not stop the process
    from booting.
    """
    try:
        return int(os.environ.get(name, "").strip() or default)
    except (TypeError, ValueError):
        return default


class Settings:
    """Typed configuration loaded from environment variables."""

    def __init__(self) -> None:
        # Storage
        self.storage_backend: str = os.environ.get("STORAGE_BACKEND", "mongo").lower()
        self.mongo_url: str = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
        self.db_name: str = os.environ.get("DB_NAME", "llm_wiki_dashboard")
        self.sqlite_db_path: str = os.environ.get("SQLITE_DB_PATH", ".data/agency.db")
        self.redis_url: str = os.environ.get("REDIS_URL", "")

        # Auth
        # Never silently fall back to a hardcoded secret — that weakens every
        # JWT issued. If SECRET_KEY is missing, use a random ephemeral one
        # (matching backend/server.py's behaviour) and log a warning so the
        # operator knows sessions will be invalidated on restart.
        # Tests set TESTING=true to suppress the warning.
        self.jwt_secret: str = os.environ.get("SECRET_KEY", "")
        if not self.jwt_secret:
            import secrets as _secrets
            self.jwt_secret = _secrets.token_hex(32)
            if os.environ.get("TESTING", "").lower() != "true":
                import logging as _logging
                _logging.getLogger("agency-config").warning(
                    "SECRET_KEY not set — using a randomly generated secret. "
                    "Sessions will be invalidated on every server restart. "
                    "Set SECRET_KEY in production."
                )
        self.jwt_algorithm: str = "HS256"
        self.admin_email: str = os.environ.get("ADMIN_EMAIL", "admin@llmrelay.local")
        self.admin_password: str = os.environ.get("ADMIN_PASSWORD", "")
        self.admin_secret: str = os.environ.get("ADMIN_SECRET", "")
        self.activation_required: str = os.environ.get("ACTIVATION_REQUIRED", "true").lower()
        self.service_token: str = os.environ.get("SERVICE_TOKEN", "")

        # OAuth
        self.github_client_id: str = os.environ.get("GITHUB_CLIENT_ID", "")
        self.github_client_secret: str = os.environ.get("GITHUB_CLIENT_SECRET", "")
        self.google_client_id: str = os.environ.get("GOOGLE_CLIENT_ID", "")
        self.google_client_secret: str = os.environ.get("GOOGLE_CLIENT_SECRET", "")
        self.oauth_redirect_base: str = os.environ.get("OAUTH_REDIRECT_BASE", "").rstrip("/")
        self.frontend_url: str = os.environ.get("FRONTEND_URL", "http://localhost:3000").rstrip("/")

        # LLM Providers
        self.nvidia_api_key: str = os.environ.get("NVIDIA_API_KEY", "")
        self.nvidia_base_url: str = os.environ.get("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com")
        # nemotron-3-super-120b-a12b retired 2026-10-30 (HTTP 404, issue #1813).
        self.nvidia_default_model: str = os.environ.get("NVIDIA_DEFAULT_MODEL", "nvidia/nemotron-3.5-super-vl-120b-a12b")
        self.cerebras_api_key: str = os.environ.get("CEREBRAS_API_KEY", "")
        self.groq_api_key: str = os.environ.get("GROQ_API_KEY", "")
        self.anthropic_api_key: str = os.environ.get("ANTHROPIC_API_KEY", "")

        # Agent Brain
        self.agent_planner_model: str = os.environ.get("AGENT_PLANNER_MODEL", "")
        self.agent_executor_model: str = os.environ.get("AGENT_EXECUTOR_MODEL", "")
        self.agent_verifier_model: str = os.environ.get("AGENT_VERIFIER_MODEL", "")
        self.agent_judge_model: str = os.environ.get("AGENT_JUDGE_MODEL", "")
        self.llm_provider: str = os.environ.get("LLM_PROVIDER", "nvidia-nim")

        # Ollama
        self.ollama_base: str = os.environ.get("OLLAMA_BASE", os.environ.get("OLLAMA_BASE_URL", ""))
        self.ollama_model: str = os.environ.get("OLLAMA_MODEL", "qwen3-coder:30b")

        # Brain Watchdog
        self.brain_watchdog_max_failures: int = int(os.environ.get("BRAIN_WATCHDOG_MAX_FAILURES", "3"))

        # Provider Router
        self.provider_cooldown_seconds: int = int(os.environ.get("PROVIDER_COOLDOWN_SECONDS", "30"))
        self.provider_ratelimit_cooldown_seconds: int = int(os.environ.get("PROVIDER_RATELIMIT_COOLDOWN_SECONDS", "20"))
        self.provider_ratelimit_cooldown_max_seconds: int = int(os.environ.get("PROVIDER_RATELIMIT_COOLDOWN_MAX_SECONDS", "120"))

        # Scheduler
        self.agency_ceo_enabled: str = os.environ.get("AGENCY_CEO_ENABLED", "true").lower()
        # CEO triage: the dispatcher periodically approves/rejects parked tasks
        # that don't need a human and turns open error alerts into fix tasks.
        self.agency_auto_triage: str = os.environ.get("AGENCY_AUTO_TRIAGE", "true").lower()
        self.agency_auto_triage_every_polls: int = _env_int("AGENCY_AUTO_TRIAGE_EVERY_POLLS", 60)
        # Trend-driven code changes are created already gated; triage may
        # approve them too (the PR still waits for a human merge).
        self.agency_triage_approve_trends: str = os.environ.get(
            "AGENCY_TRIAGE_APPROVE_TRENDS", "true"
        ).lower()
        # SAM floating avatar: on by default, admins-only unless widened.
        self.sam_avatar_enabled: str = os.environ.get("SAM_AVATAR_ENABLED", "true").lower()
        self.sam_avatar_scope: str = os.environ.get("SAM_AVATAR_SCOPE", "admins").lower()
        self.run_background_in_web: str = os.environ.get("RUN_BACKGROUND_IN_WEB", "true").lower()
        self.run_hermes_in_process: str = os.environ.get("RUN_HERMES_IN_PROCESS", "true").lower()
        self.cron_secret: str = os.environ.get("CRON_SECRET", "")

        # Testing
        self.testing: str = os.environ.get("TESTING", "").lower()

        # Telegram
        self.telegram_bot_token: str = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.telegram_chat_id: str = os.environ.get("TELEGRAM_CHAT_ID", "")

        # GitHub
        self.gh_pat: str = os.environ.get("GH_PAT", os.environ.get("GH_TOKEN", os.environ.get("GITHUB_TOKEN", "")))
        self.github_repository: str = os.environ.get("GITHUB_REPOSITORY", "strikersam/autonomous-ai-agency")

        # Runtime
        self.runtime_external_disabled: str = os.environ.get("RUNTIME_EXTERNAL_DISABLED", "").lower()
        self.runtime_hermes_enabled: str = os.environ.get("RUNTIME_HERMES_ENABLED", "true").lower()

        # Observability
        self.langfuse_secret_key: str = os.environ.get("LANGFUSE_SECRET_KEY", "")
        self.langfuse_public_key: str = os.environ.get("LANGFUSE_PUBLIC_KEY", "")
        self.langfuse_host: str = os.environ.get("LANGFUSE_HOST", "")

        # App
        self.api_keys: str = os.environ.get("API_KEYS", "")
        self.router_health_check_enabled: str = os.environ.get("ROUTER_HEALTH_CHECK_ENABLED", "true").lower()

        # Self-bootstrap
        self.self_bootstrap_enabled: str = os.environ.get("SELF_BOOTSTRAP_ENABLED", "true").lower()

        # Portfolio materializer (default ON — flag is the rollback lever)
        self.portfolio_materialize_enabled: str = os.environ.get("PORTFOLIO_MATERIALIZE_ENABLED", "true").lower()
        # Initiatives turned into tasks per pass, and dispatcher polls between
        # automatic passes (~5 min at the 5 s poll; the dispatcher also runs a
        # pass whenever its queue is empty). Failed portfolio tasks are retried
        # this many times before they wait for a human.
        self.portfolio_materialize_max: int = _env_int("PORTFOLIO_MATERIALIZE_MAX", 3)
        self.portfolio_auto_materialize_every_polls: int = _env_int(
            "PORTFOLIO_AUTO_MATERIALIZE_EVERY_POLLS", 60
        )
        self.portfolio_retry_max: int = _env_int("PORTFOLIO_RETRY_MAX", 2)
        # Tasks each usable brain provider carries at once; the dispatcher
        # never runs more than usable providers x this. 0 turns sizing off.
        self.task_slots_per_provider: int = _env_int("TASK_SLOTS_PER_PROVIDER", 1)
        # How long a task waits for any brain provider before it is parked as BLOCKED.
        self.task_outage_wait_hours: int = _env_int("TASK_OUTAGE_WAIT_HOURS", 72)
        # A re-queued task continues from its saved steps (agent/run_resume.py).
        self.task_resume_raw: str = os.environ.get("TASK_RESUME_ENABLED", "true").strip().lower()

        # Free-LLM-API model catalog sync (UNIT 8 — default ON).
        # When ON, the catalog (config/models.yaml) + active BrainConfig are
        # mirrored to the DB + the GET /api/catalog/models endpoint is enabled,
        # so external services can query which models are available. Advisory-
        # only — does NOT change brain routing (resolve_component_model() is
        # still the single source of truth for model resolution). The flag is
        # the rollback lever if the catalog endpoint causes issues.
        self.freellm_api_model_catalog_enabled: str = os.environ.get(
            "FREELLM_API_MODEL_CATALOG_ENABLED", "true"
        ).lower()

        # Whether the UNIT 8 catalog also publishes providers the LLM router
        # knows about (config/llm/providers.yaml, ADR-008). Default OFF: the
        # catalog document is a contract external services read, so widening
        # it is an operator decision, not a side effect of installing the
        # router.
        self.freellm_catalog_include_router: str = os.environ.get(
            "FREELLM_CATALOG_INCLUDE_ROUTER", "false"
        ).lower()

        # Self-repo autonomous shipping (default ON — flag is the rollback
        # lever). When ON, portfolio-materialized and ceo_direct GitHub-issue
        # tasks get auto_commit + repo context injected so the agent's
        # changes actually reach git (commit -> feature branch -> PR) instead
        # of being discarded when the worktree is cleaned up. Turning this
        # off reverts to report-only execution for these task types; it does
        # NOT affect the Telegram/chat agents, which set auto_commit
        # explicitly per-call regardless of this flag. Master can never be
        # touched directly and agents can never self-merge — see
        # agent/autonomy_gate.py — so this flag only controls whether a PR
        # gets opened at all, never a merge or a direct push.
        self.self_repo_auto_commit_enabled: str = os.environ.get(
            "SELF_REPO_AUTO_COMMIT_ENABLED", "true"
        ).lower()

        # Optional North Mini Code override. Keep the Brain card's selected
        # role models as the default local coding path; operators may opt in.
        self.north_mini_code_default: str = os.environ.get(
            "NORTH_MINI_CODE_DEFAULT", "false"
        ).lower()

        # Explicit interleaved-thinking control for thinking-capable Ollama
        # models (North Mini Code, deepseek-r1, qwen3, …). Passed as
        # `reasoning_effort` on the Ollama OpenAI-compatible /v1/chat/completions
        # call ("high"/"medium"/"low" → thinking on at that effort). North Mini
        # Code "works best with thinking on", and Ollama already auto-enables it
        # for capable models when this is omitted — so the DEFAULT (unset) leaves
        # behaviour unchanged. Set this only to pin/force the effort level. Any
        # value other than high/medium/low is treated as unset.
        self.ollama_reasoning_effort: str = os.environ.get(
            "OLLAMA_REASONING_EFFORT", ""
        ).strip().lower()
        # ROLE_REASONING_EFFORT_ENABLED — per-role effort tiers for Ollama thinking
        # models (planner/judge high, executor/verifier medium), overriding the
        # single global pin above. Default on; off restores the global-only path.
        self.role_reasoning_effort_enabled_raw: str = os.environ.get(
            "ROLE_REASONING_EFFORT_ENABLED", "true"
        )

        # Nemotron 3 (the default free NVIDIA NIM brain) thinks by default,
        # which multiplies latency several-fold and routinely pushes a
        # plan → execute → verify run past TASK_EXECUTION_TIMEOUT_SEC. Default
        # "false" sends chat_template_kwargs.enable_thinking=false for those
        # models; "true" leaves the request untouched (model default: thinking).
        self.nemotron_thinking: str = os.environ.get(
            "NEMOTRON_THINKING", "false"
        ).strip().lower()

        # Default effort level for Anthropic adaptive-thinking models
        # (output_config.effort). Mirrors Claude Code's maxEffortLevel concept.
        # Valid values: low / medium / high / xhigh / max; empty = let model decide.
        self.anthropic_default_effort: str = os.environ.get(
            "ANTHROPIC_DEFAULT_EFFORT", ""
        ).strip().lower()

        # ── Render MCP (platform-level debugging + environment monitoring) ──
        # The agency runs on Render, but nothing inside the process can see the
        # *platform* view: build/deploy failures, OOM kills, restarts, CPU and
        # memory ceilings. agent/log_monitor.py only ever sees logs this Python
        # process emitted, so a container that died before FastAPI booted is
        # invisible to it. The Render MCP server (render-oss/render-mcp-server)
        # exposes exactly that missing view over MCP, and these settings point
        # the agency at it.
        self.render_api_key: str = os.environ.get("RENDER_API_KEY", "")
        # Streamable-HTTP endpoint of a Render MCP server. In production this
        # is the `agency-render-mcp` sidecar declared in render.yaml, reached
        # over Render's private network. The default is the loopback form so a
        # developer running `render-mcp-server -t http` locally (it binds
        # :10000 and serves /mcp — upstream cmd/server.go) needs no config.
        self.render_mcp_url: str = os.environ.get(
            "RENDER_MCP_URL", "http://127.0.0.1:10000/mcp"
        ).rstrip("/")
        # Render workspace (owner) ID passed explicitly on every resource tool
        # call. Upstream deprecated implicit session-scoped workspace
        # selection, so we always pass it when known.
        self.render_workspace_id: str = os.environ.get("RENDER_WORKSPACE_ID", "")
        # Comma-separated Render resource IDs the ops loop watches. Empty means
        # "discover every service in the workspace via list_services".
        self.render_service_ids: str = os.environ.get("RENDER_SERVICE_IDS", "")
        # Master switch for the autonomous Render ops loop. Default ON:
        # platform monitoring is the standing state of this deployment, not an
        # opt-in an operator has to remember after an incident. This is safe to
        # default on only because `is_render_ops_enabled` also requires
        # RENDER_API_KEY — an install with no Render credentials stays dormant
        # rather than failing a tick every ten minutes.
        self.render_ops_enabled: str = os.environ.get("RENDER_OPS_ENABLED", "true").lower()
        self.render_ops_interval_seconds: int = _env_int("RENDER_OPS_INTERVAL_SECONDS", 600)
        # Default-deny for mutating Render tools (trigger_deploy,
        # update_environment_variables, create_*). Reading production state is
        # safe and is what "100% autonomous debugging" needs; changing a live
        # service's environment is not something a loop should do because a flag
        # was left at its default.
        self.render_mcp_allow_writes: str = os.environ.get(
            "RENDER_MCP_ALLOW_WRITES", "false"
        ).lower()

        # ── Altare MCP (the platform the backend runs on) ──
        # A read-only team API token (Team → Settings → API tokens). Everything
        # below stays dormant without it. Not AGENCY_ALTARE_API_KEY: that one is for
        # Altare's model API and cannot see deploys.
        self.altare_token: str = os.environ.get("AGENCY_ALTARE_TOKEN", "").strip()
        # Comma-separated app names or ids to watch; empty = all the token can see.
        self.altare_apps: str = os.environ.get("AGENCY_ALTARE_APPS", "")
        self.altare_ops_enabled: str = os.environ.get("ALTARE_OPS_ENABLED", "true").lower()
        self.altare_ops_interval_seconds: int = _env_int("ALTARE_OPS_INTERVAL_SECONDS", 600)

        # ── Playwright MCP (browser automation for agents) ──────────────────
        # Lets an agent verify a deployed UI actually works instead of
        # inferring it from the diff. Unset by default: it needs a running
        # `npx @playwright/mcp --port <n>` (or equivalent) to point at, and a
        # declared-but-absent server would just report unreachable forever.
        self.playwright_mcp_url: str = os.environ.get("PLAYWRIGHT_MCP_URL", "").rstrip("/")

        # ── Browser automation for agents (agent/browser.py) ────────────────
        # A real browser lets agents click, fill forms, and read JS-rendered
        # pages that the plain fetch_url path cannot. Browserbase is the
        # low-RAM path: the browser runs in Browserbase's cloud and this
        # process only connects to it over CDP, so it never launches a local
        # Chromium (~400MB resident). With no Browserbase key set, the session
        # falls back to a local headless Chromium, which needs the browser
        # binaries in the image (`playwright install chromium`).
        self.browser_automation_enabled_raw: str = os.environ.get(
            "BROWSER_AUTOMATION_ENABLED", "false"
        ).lower()
        self.browserbase_api_key: str = os.environ.get("BROWSERBASE_API_KEY", "")
        self.browserbase_project_id: str = os.environ.get("BROWSERBASE_PROJECT_ID", "")

        # ── Web Reach egress domain policy (agent/web_reach.py) ─────────────
        # Optional comma-separated domain lists for agent web-access policy.
        # Both default to empty, which preserves the existing fully-open
        # behaviour so no existing deploy is affected by adding these fields.
        #
        # WEB_REACH_ALLOWED_DOMAINS — when non-empty, only requests whose
        #   resolved host matches a listed domain (exact or subdomain) are
        #   permitted. An LLM-fetched URL whose host isn't in this list is
        #   refused before any network call.
        # WEB_REACH_BLOCKED_DOMAINS — when non-empty, requests whose resolved
        #   host matches a listed domain are refused regardless of the allow
        #   list. Evaluated after the SSRF guard and before allowed-list check,
        #   so it can never suppress the SSRF guard.
        # Both checks run inside _egress_policy_reason() in web_reach.py, which
        # is consulted AFTER the SSRF checks — a permissive allow-list can never
        # open a private-address hole, because the private-address check runs first.
        self.web_reach_allowed_domains: str = os.environ.get(
            "WEB_REACH_ALLOWED_DOMAINS", ""
        )
        self.web_reach_blocked_domains: str = os.environ.get(
            "WEB_REACH_BLOCKED_DOMAINS", ""
        )
        # WEB_REACH_ENABLED — master switch for every agent web tool
        # (fetch_url, youtube_transcript, web_search, fetch_rss, browse_page).
        # Default on; when off the tools refuse and drop out of the tool prompt.
        self.web_reach_enabled_raw: str = os.environ.get("WEB_REACH_ENABLED", "true")
        # WEB_REACH_EGRESS_IDENTITY_GUARD — refuse an agent web request whose URL,
        # query or body contains an address listed in OPERATOR_EMAILS. Default off:
        # it changes what agents may send, so an operator opts in.
        self.web_reach_egress_identity_guard_raw: str = os.environ.get(
            "WEB_REACH_EGRESS_IDENTITY_GUARD", "false"
        )
        # OPERATOR_EMAILS — comma-separated addresses that must never leave the
        # process on an agent's outbound request. Empty by default.
        self.operator_emails_raw: str = os.environ.get("OPERATOR_EMAILS", "")
        # MODEL_AUTO_HEAL_ENABLED — move stored model choices off ids a provider
        # has retired (packages/ai/model_retirement.py). Default on.
        self.model_auto_heal_raw: str = os.environ.get("MODEL_AUTO_HEAL_ENABLED", "true")
        # IMPROVEMENT_TEST_SCAN_ENABLED — let the improvement loop run the whole
        # pytest suite inside the serving container. Default off (see property).
        self.improvement_test_scan_raw: str = os.environ.get("IMPROVEMENT_TEST_SCAN_ENABLED", "false")
        # PROVIDER_FUNDS_QUARANTINE_HOURS — how long a provider that answered a
        # credits/billing refusal (HTTP 402, or a body naming credit/billing) stays
        # out of the brain chain before it is probed again. 0 restores the old
        # behaviour: switched off until a human switches it back on.
        self.provider_funds_quarantine_hours_raw: str = os.environ.get(
            "PROVIDER_FUNDS_QUARANTINE_HOURS", "24"
        )
        # PROVIDER_AUTO_DISABLE_REPROBE_HOURS — how long a provider auto-disabled
        # for a 401/403 (revoked key) stays out before it is probed once more.
        # 0 restores the old behaviour: switched off until re-enabled by hand.
        self.provider_auto_disable_reprobe_hours_raw: str = os.environ.get(
            "PROVIDER_AUTO_DISABLE_REPROBE_HOURS", "6"
        )
        # AGENT_TOOL_OUTPUT_OFFLOAD — keep the full text of tool output the agent
        # loop shortens, retrievable via read_tool_output. Default on.
        self.agent_tool_output_offload_raw: str = os.environ.get(
            "AGENT_TOOL_OUTPUT_OFFLOAD", "true"
        )

        # AGENT_OBSERVATION_MAX_CHARS — cap on each recent tool result the agent
        # loop shows the model verbatim. Uncapped, four whole-file reads reached
        # ~60k tokens and a local model never finished reading the prompt.
        self.agent_observation_max_chars_raw: str = os.environ.get(
            "AGENT_OBSERVATION_MAX_CHARS", "12000"
        )

        # AGENT_MAX_EXPLORE_CALLS — inspection calls one step may make before it
        # must write. 15 at 2-3 minutes each on a local model is ~40 minutes of
        # reading per step, which ran tasks out of time with nothing written.
        self.agent_max_explore_calls_raw: str = os.environ.get(
            "AGENT_MAX_EXPLORE_CALLS", "15"
        )

        # AGENCY_CYCLE_TIMEOUT_SEC — cap on one CEO cycle. The fixed 300 s cancelled
        # cycles whose few brain calls queued behind tasks on a local model.
        self.agency_cycle_timeout_sec_raw: str = os.environ.get("AGENCY_CYCLE_TIMEOUT_SEC", "900")

        # AGENCY_MAX_OPEN_PRS — while this many of the agency's own pull requests
        # are open, it queues no work that would open another one. 0 = no limit.
        self.agency_max_open_prs_raw: str = os.environ.get("AGENCY_MAX_OPEN_PRS", "5")

        # AGENCY_DELIVERY_REVIEW — the CEO checks each cycle whether work reaches Done,
        # and orders the repair of what stops it (agent/ceo_supervision.py).
        self.agency_delivery_review: str = os.environ.get("AGENCY_DELIVERY_REVIEW", "true").lower()

        # AGENCY_STATE_PERSISTENCE_ENABLED — mirror the per-user token ledger,
        # sticky approval grants and the tool-output offload store into the
        # shared DB so they survive restarts and hold across workers. Default on.
        self.agency_state_persistence_enabled_raw: str = os.environ.get(
            "AGENCY_STATE_PERSISTENCE_ENABLED", "true"
        )

        # ── Agent-to-agent delegation (agent/delegation.py) ────────────────
        # AGENT_DELEGATION_ENABLED — lets an executing agent hand work to a
        # specialist through the task store. Default off; when off the tools
        # refuse and drop out of the tool prompt. The cap bounds delegations
        # one parent session may create.
        self.agent_delegation_enabled_raw: str = os.environ.get("AGENT_DELEGATION_ENABLED", "false")
        self.agent_delegation_max_per_session: int = _env_int("AGENT_DELEGATION_MAX_PER_SESSION", 5)

        # AGENT_CODE_MODE_ENABLED — lets the executor batch several read-only
        # tool calls into one run_code program (agent/code_mode.py) instead of
        # one LLM round trip per call. Default on.
        self.agent_code_mode_enabled_raw: str = os.environ.get("AGENT_CODE_MODE_ENABLED", "true")
        # AGENT_CODE_MODE_HOLDOUT_PERCENT — share of steps run WITHOUT run_code
        # so agent/code_mode_metrics.py can compare the two arms (phase 2).
        self.agent_code_mode_holdout_percent: int = _env_int("AGENT_CODE_MODE_HOLDOUT_PERCENT", 10)
        # Code Mode phases 3-5 and 7 (agent/code_mode_connectors.py,
        # backend/code_mode_mcp_router.py). All read-only.
        self.agent_code_mode_compact_catalog_raw: str = os.environ.get("AGENT_CODE_MODE_COMPACT_CATALOG", "false")
        self.agent_code_mode_mcp_raw: str = os.environ.get("AGENT_CODE_MODE_MCP_ENABLED", "true")
        self.agent_code_mode_openapi_raw: str = os.environ.get("AGENT_CODE_MODE_OPENAPI_ENABLED", "true")
        self.agent_code_mode_snippets_raw: str = os.environ.get("AGENT_CODE_MODE_SNIPPETS_ENABLED", "true")
        # Phase 6 (agent/write_gate.py): programs may propose writes, applied only after
        # the Verifier and a human approve. Off unless an operator turns it on.
        self.agent_code_mode_writes_raw: str = os.environ.get("AGENT_CODE_MODE_WRITES_ENABLED", "false")
        self.code_mode_mcp_server_raw: str = os.environ.get("CODE_MODE_MCP_SERVER_ENABLED", "true")

        # ── Code graph (agent/code_graph.py) ────────────────────────────────
        # Structural code queries — who calls a function, what a diff touches —
        # for any of 162 languages, via the codebase-memory-mcp CLI. Opt-in:
        # the native indexer is not in the default image (INSTALL_CODE_GRAPH
        # build arg adds it) and a full index of a large repo is too heavy for
        # the 512MB Render free tier — use CODE_GRAPH_MODE=fast there.
        self.code_graph_enabled_raw: str = os.environ.get(
            "CODE_GRAPH_ENABLED", "false"
        ).lower()
        self.code_graph_bin: str = os.environ.get(
            "CODE_GRAPH_BIN", "codebase-memory-mcp"
        )
        self.code_graph_timeout_seconds: int = _env_int(
            "CODE_GRAPH_TIMEOUT_SECONDS", 180
        )
        # Index depth passed to `index_repository --mode`. "full" adds semantic
        # edges; "fast" builds the call graph only. Measured on this repo:
        # full peaks ~395MB / ~34 CPU-s, fast ~65MB / ~7 CPU-s with the same
        # trace results — fast is what fits the 512MB, 0.15-CPU Render tier.
        self.code_graph_mode: str = os.environ.get(
            "CODE_GRAPH_MODE", "full"
        ).strip().lower()

        # ── Model deny-list (packages/ai/model_policy.py) ────────────────────
        # Comma-separated model ids (fnmatch globs allowed) that are never
        # dispatched, on any provider. An operator control (Platform controls),
        # re-read per call, so a block lands without a redeploy.
        self.denied_model_ids_raw: str = os.environ.get("DENIED_MODEL_IDS", "")

        # ── Operational-incident tracker (agent/operational_incidents.py) ────
        # Operational failures (timeouts, "all runtimes failed", rate limits)
        # never become code-fix tasks — an LLM editing source cannot fix a
        # saturated free tier. They are counted instead, and a signature that
        # recurs past the threshold inside the window is diagnosed and filed
        # once. These four values are the anti-storm bounds: raising the
        # threshold or lowering the cap makes the tracker quieter, never
        # louder.
        self.ops_incident_threshold: int = _env_int("OPS_INCIDENT_THRESHOLD", 4)
        self.ops_incident_window_seconds: int = _env_int(
            "OPS_INCIDENT_WINDOW_SECONDS", 1800
        )
        self.ops_incident_cooldown_seconds: int = _env_int(
            "OPS_INCIDENT_COOLDOWN_SECONDS", 21600
        )
        self.ops_incident_max_per_hour: int = _env_int("OPS_INCIDENT_MAX_PER_HOUR", 3)
        # How far back the incident pulls Render logs when building evidence.
        self.ops_incident_lookback_minutes: int = _env_int(
            "OPS_INCIDENT_LOOKBACK_MINUTES", 20
        )

        # ── Agent governance (packages/governance) ───────────────────────
        # Master switch. Default ON, but note that the *policy* ships in
        # `observe` mode, so enabling governance changes no behaviour — it
        # only starts producing identity-attributed audit events and
        # would-block counts. Enforcement is a separate, deliberate step
        # (`mode: enforce` in the policy file). Set false to remove the layer
        # entirely without a deploy if it ever misbehaves.
        self.governance_enabled_raw: str = os.environ.get(
            "GOVERNANCE_ENABLED", "true"
        ).strip().lower()
        self.governance_policy_path: str = os.environ.get(
            "GOVERNANCE_POLICY_PATH", "config/agent_policy.yaml"
        )
        self.governance_sandbox_profiles_path: str = os.environ.get(
            "GOVERNANCE_SANDBOX_PROFILES_PATH", "config/sandbox_profiles.yaml"
        )
        # "auto" probes docker, then e2b, then falls back to local. Pin to a
        # named backend only when the probe order is wrong for your install.
        self.governance_sandbox_backend: str = os.environ.get(
            "GOVERNANCE_SANDBOX_BACKEND", "auto"
        ).strip().lower()
        # Ring-buffer size for the in-memory audit trail. The durable record
        # is the structured log line; this only bounds what the dashboard and
        # API can page back through.
        self.governance_audit_capacity: int = _env_int("GOVERNANCE_AUDIT_CAPACITY", 2000)
        # How long an agent waits on a human approval before the request
        # expires and the action is denied.
        self.governance_approval_ttl_s: int = _env_int("GOVERNANCE_APPROVAL_TTL_S", 300)
        # Local-development escape hatch: approve high-risk actions without a
        # human. Off by default and audited as `resolved_by=auto-approve`
        # whenever it fires, so its use is always visible in the trail.
        self.governance_auto_approve_raw: str = os.environ.get(
            "GOVERNANCE_AUTO_APPROVE", "false"
        ).strip().lower()
        # Sticky approval grants: an operator may approve one action "for this
        # session" so the same agent session is not asked again. The TTL bounds
        # how long such a grant lives; the flag disables the feature entirely.
        self.governance_session_grants_enabled_raw: str = os.environ.get(
            "GOVERNANCE_SESSION_GRANTS_ENABLED", "true"
        ).strip().lower()
        self.governance_grant_ttl_s: int = _env_int("GOVERNANCE_GRANT_TTL_S", 3600)
        # Organization baseline denies (config/agent_policy.yaml) block even in
        # observe mode. Off: observe mode records them without blocking.
        self.governance_baseline_enforced_raw: str = os.environ.get(
            "GOVERNANCE_BASELINE_ENFORCED", "true"
        ).strip().lower()
        # The /mcp-internal shell surface answers only loopback callers.
        self.mcp_loopback_only_raw: str = os.environ.get(
            "MCP_LOOPBACK_ONLY", "true"
        ).strip().lower()
        # How long one dispatched task may run. Read at the start of each run.
        self.task_execution_timeout_sec_raw: str = os.environ.get("TASK_EXECUTION_TIMEOUT_SEC", "600")
        # Rule 49: a task reaches DONE only with an independent PASS verdict
        # (tasks/verification.py). Off restores the old "agent says done" path.
        self.task_verification_required_raw: str = os.environ.get(
            "TASK_VERIFICATION_REQUIRED", "true"
        ).strip().lower()
        # The agent loop's evidence report (agent/verification_evidence.py) can only
        # make a task's verdict stricter: failed checks turn an approval into FAIL,
        # missing or untrustworthy evidence withholds it, and a verified high-risk
        # change waits for a person. Off: the report is still recorded, not enforced.
        self.verification_policy_enforced_raw: str = os.environ.get(
            "VERIFICATION_POLICY_ENFORCED", "true"
        ).strip().lower()
        # Runtimes with no judge of their own (Claude Code, Hermes, ...) get an
        # independent verifier: their PR is run in E2B and reviewed (rule 49).
        self.task_independent_verifier_raw: str = os.environ.get(
            "TASK_INDEPENDENT_VERIFIER", "true"
        ).strip().lower()
        # A verifier clears the review queue: approves parked tasks that are not
        # sloppy and completes finished ones it verifies (tasks/review_autopilot.py).
        self.agency_review_autopilot_raw: str = os.environ.get(
            "AGENCY_REVIEW_AUTOPILOT", "true"
        ).strip().lower()
        # One switch for work without a person: merging verified pull requests, building
        # ideas judged useful, sending failed work back, closing rejected agency ideas.
        self.agency_full_autonomy_raw: str = os.environ.get(
            "AGENCY_FULL_AUTONOMY", "true"
        ).strip().lower()
        # Agents run byte-compile + the matching tests on every step's change
        # (inside the E2B sandbox when one is attached); without an executed
        # check a judge approval is not proof (rule 49). On by default.
        self.agent_empirical_verify_raw: str = os.environ.get(
            "AGENT_EMPIRICAL_VERIFY", "true"
        ).strip().lower()
        self.agent_empirical_verify_timeout: int = _env_int("AGENT_EMPIRICAL_VERIFY_TIMEOUT", 120)
        # Install the project's requirements in the E2B sandbox before the
        # first scoped test run, so tests can import the code under test.
        self.agent_sandbox_install_deps_raw: str = os.environ.get(
            "AGENT_SANDBOX_INSTALL_DEPS", "true"
        ).strip().lower()
        # Screenshot changed pages with the browser and attach them to the
        # task's verification report as proof for UI changes.
        self.agent_ui_evidence_raw: str = os.environ.get(
            "AGENT_UI_EVIDENCE", "true"
        ).strip().lower()
        # Backpressure rather than resource exhaustion once many agents run
        # at once — see the multi-agent scaling notes in docs/governance.
        self.governance_max_sandboxes: int = _env_int("GOVERNANCE_MAX_SANDBOXES", 8)
        self.governance_artifacts_dir: str = os.environ.get(
            "GOVERNANCE_ARTIFACTS_DIR", ".artifacts"
        )

    @property
    def governance_enabled(self) -> bool:
        """When True, the governance layer evaluates and audits agent actions.

        This is *not* the enforcement switch — the policy file's ``mode``
        controls whether verdicts are acted on. Enabling governance alone is
        behaviour-neutral by design.
        """
        return self.governance_enabled_raw in {"1", "true", "yes", "on"}

    @property
    def governance_auto_approve(self) -> bool:
        """When True, approval-gated actions self-approve. Local dev only."""
        return self.governance_auto_approve_raw in {"1", "true", "yes", "on"}

    @property
    def governance_session_grants_enabled(self) -> bool:
        """When True, an approval may be widened into a session-scoped grant."""
        return self.governance_session_grants_enabled_raw in {"1", "true", "yes", "on"}

    @property
    def improvement_test_scan_enabled(self) -> bool:
        """True only when an operator lets the improvement loop run pytest in production.

        Off by default: the serving container (0.15 vCPU, 512 MB on Render free)
        ran the full suite at every boot and every 6 h under a 120 s timeout it
        could not meet, pinning the CPU and finding nothing. CI runs the suite.
        """
        return self.improvement_test_scan_raw.strip().lower() in {"1", "true", "yes", "on"}

    @property
    def model_auto_heal_enabled(self) -> bool:
        """False only when an operator switched retired-model auto-replacement off."""
        return self.model_auto_heal_raw.strip().lower() not in {"0", "false", "no", "off"}

    @property
    def provider_funds_quarantine_sec(self) -> float:
        """Seconds a funds-refusing provider stays out of the chain; 0 = until re-enabled."""
        try:
            hours = float(self.provider_funds_quarantine_hours_raw.strip() or 24)
        except ValueError:
            hours = 24.0
        return max(0.0, min(hours, 24.0 * 30)) * 3600.0

    @property
    def governance_baseline_enforced(self) -> bool:
        """When True, baseline deny rules block even while the policy is in observe mode."""
        return self.governance_baseline_enforced_raw in {"1", "true", "yes", "on"}

    @property
    def mcp_loopback_only(self) -> bool:
        """When True, the in-process MCP server refuses non-loopback clients."""
        return self.mcp_loopback_only_raw in {"1", "true", "yes", "on"}

    @property
    def provider_auto_disable_reprobe_sec(self) -> float:
        """Seconds an auto-disabled provider stays out before a re-probe; 0 = manual."""
        try:
            hours = float(self.provider_auto_disable_reprobe_hours_raw.strip() or 6)
        except ValueError:
            hours = 6.0
        if not math.isfinite(hours):
            hours = 6.0
        return max(0.0, min(hours, 24.0 * 30)) * 3600.0

    @property
    def task_resume_enabled(self) -> bool:
        """When True, a re-queued task continues from its last finished step."""
        return self.task_resume_raw in {"1", "true", "yes", "on"}

    @property
    def task_execution_timeout_sec(self) -> float:
        """Seconds one dispatched task may run; 600 when unset or not a positive number."""
        try:
            value = float(self.task_execution_timeout_sec_raw)
        except ValueError:
            return 600.0
        return value if 0 < value < float("inf") else 600.0

    @property
    def task_verification_required(self) -> bool:
        """When True, DONE needs a PASS/PASS+NOTES verdict from an independent verifier."""
        return self.task_verification_required_raw in {"1", "true", "yes", "on"}

    @property
    def verification_policy_enforced(self) -> bool:
        """When True, the run's evidence decision gates the task verdict and high-risk approval."""
        return self.verification_policy_enforced_raw in {"1", "true", "yes", "on"}

    @property
    def task_independent_verifier(self) -> bool:
        """When True, runs from runtimes without a judge are independently verified."""
        return self.task_independent_verifier_raw in {"1", "true", "yes", "on"}

    @property
    def agency_review_autopilot(self) -> bool:
        """When True, a verifier approves/completes review-queue tasks instead of a person."""
        return self.agency_review_autopilot_raw in {"1", "true", "yes", "on"}

    @property
    def agency_full_autonomy(self) -> bool:
        """When True, verified work merges and useful ideas are built without a person."""
        return self.agency_full_autonomy_raw in {"1", "true", "yes", "on"}

    @property
    def agent_empirical_verify(self) -> bool:
        """When True, agents execute compile + scoped tests before a step counts."""
        return self.agent_empirical_verify_raw in {"1", "true", "yes", "on"}

    @property
    def agent_sandbox_install_deps(self) -> bool:
        """When True, the sandbox installs project requirements before tests."""
        return self.agent_sandbox_install_deps_raw in {"1", "true", "yes", "on"}

    @property
    def agent_ui_evidence(self) -> bool:
        """When True, UI changes are screenshotted as verification evidence."""
        return self.agent_ui_evidence_raw in {"1", "true", "yes", "on"}

    @property
    def is_testing(self) -> bool:
        return self.testing == "true"

    @property
    def render_service_id_list(self) -> list[str]:
        """``RENDER_SERVICE_IDS`` split into a clean list (empty when unset)."""
        return [s.strip() for s in self.render_service_ids.split(",") if s.strip()]

    @property
    def is_render_mcp_configured(self) -> bool:
        """True when there is both an API key and an endpoint to reach."""
        return bool(self.render_api_key and self.render_mcp_url)

    @property
    def is_render_ops_enabled(self) -> bool:
        """When True, the Render ops loop runs. On by default.

        Also requires ``is_render_mcp_configured``. That is not a second
        off-switch: ``RENDER_API_KEY`` cannot be committed, so the credential
        check is what lets the flag default to on without an install that has
        no Render credentials failing a tick every ten minutes. Combined here
        rather than rediscovered at each call site."""
        return (
            self.render_ops_enabled in {"1", "true", "yes", "on"}
            and self.is_render_mcp_configured
        )

    @property
    def is_render_mcp_write_allowed(self) -> bool:
        """When True, mutating Render MCP tools may be called. Default False."""
        return self.render_mcp_allow_writes in {"1", "true", "yes", "on"}

    @property
    def is_altare_ops_enabled(self) -> bool:
        """True when the Altare deploy monitor may run: switched on, with a token."""
        return (
            str(self.altare_ops_enabled).lower() in {"1", "true", "yes", "on"}
            and bool(self.altare_token)
        )

    @property
    def browser_automation_enabled(self) -> bool:
        """When True, agents may drive a real browser (agent/browser.py)."""
        return self.browser_automation_enabled_raw in {"1", "true", "yes", "on"}

    @property
    def denied_model_patterns(self) -> tuple[str, ...]:
        """Lower-cased DENIED_MODEL_IDS entries; empty when nothing is denied."""
        parts = (p.strip().lower() for p in self.denied_model_ids_raw.split(","))
        return tuple(p for p in parts if p)

    @property
    def web_reach_enabled(self) -> bool:
        """False only when an operator switched agent web access off."""
        return self.web_reach_enabled_raw.strip().lower() not in {"0", "false", "no", "off"}

    @property
    def web_reach_egress_identity_guard(self) -> bool:
        """True only when an operator switched the outbound identity guard on."""
        return self.web_reach_egress_identity_guard_raw.strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }

    @property
    def operator_emails(self) -> tuple[str, ...]:
        """Addresses configured in OPERATOR_EMAILS, comma-separated."""
        return tuple(part.strip() for part in self.operator_emails_raw.split(",") if part.strip())

    @property
    def agent_tool_output_offload(self) -> bool:
        """False only when an operator switched tool-output offload off."""
        return self.agent_tool_output_offload_raw.strip().lower() not in {"0", "false", "no", "off"}

    @property
    def agency_cycle_timeout_sec(self) -> int:
        """Seconds one CEO cycle may take (60-3600; bad value → 900)."""
        try:
            return min(3600, max(60, int(self.agency_cycle_timeout_sec_raw.strip())))
        except (TypeError, ValueError):
            return 900

    @property
    def is_agency_delivery_review_enabled(self) -> bool:
        return self.agency_delivery_review.strip() in {"1", "true", "yes", "on"}

    @property
    def agency_max_open_prs(self) -> int:
        """Open agency pull requests that stop new code work (0-50, 0 = no limit; bad value → 5)."""
        try:
            return min(50, max(0, int(self.agency_max_open_prs_raw.strip())))
        except (TypeError, ValueError):
            return 5

    @property
    def agent_max_explore_calls(self) -> int:
        """Inspection calls per step before it must write (1-50; bad value → 15)."""
        try:
            return min(50, max(1, int(self.agent_max_explore_calls_raw.strip())))
        except (TypeError, ValueError):
            return 15

    @property
    def agent_observation_max_chars(self) -> int:
        """Max characters of one recent tool result in the prompt (floor 1000; bad value → 12000)."""
        try:
            return max(1000, int(self.agent_observation_max_chars_raw.strip()))
        except (TypeError, ValueError):
            return 12000

    @property
    def agency_state_persistence_enabled(self) -> bool:
        """False only when an operator switched durable state persistence off."""
        return self.agency_state_persistence_enabled_raw.strip().lower() not in {"0", "false", "no", "off"}

    @property
    def agent_delegation_enabled(self) -> bool:
        """True only when an operator switched agent-to-agent delegation on."""
        return self.agent_delegation_enabled_raw.strip().lower() in {"1", "true", "yes", "on"}

    @staticmethod
    def _truthy(raw: str) -> bool:
        return raw.strip().lower() in {"1", "true", "yes", "on"}

    @property
    def agent_code_mode_compact_catalog(self) -> bool:
        """True when run_code steps get a one-line tool index instead of the full catalogue."""
        return self._truthy(self.agent_code_mode_compact_catalog_raw)

    @property
    def agent_code_mode_mcp(self) -> bool:
        """True when run_code programs may call read-only MCP server tools (mcp.<server>.<tool>)."""
        return self._truthy(self.agent_code_mode_mcp_raw)

    @property
    def agent_code_mode_openapi(self) -> bool:
        """True when run_code programs may call configured OpenAPI connectors (api.<name>)."""
        return self._truthy(self.agent_code_mode_openapi_raw)

    @property
    def agent_code_mode_snippets(self) -> bool:
        """True when agents may save run_code programs and re-run them (snippets.run)."""
        return self._truthy(self.agent_code_mode_snippets_raw)

    @property
    def agent_code_mode_writes(self) -> bool:
        """True when run_code programs may propose edit_file/write_file calls (approval-gated)."""
        return self._truthy(self.agent_code_mode_writes_raw)

    @property
    def code_mode_mcp_server(self) -> bool:
        """True when /api/code-mode/mcp serves the agency API through search/execute."""
        return self._truthy(self.code_mode_mcp_server_raw)

    @property
    def agent_code_mode_enabled(self) -> bool:
        """True only when an operator switched Code Mode (run_code) on."""
        return self.agent_code_mode_enabled_raw.strip().lower() in {"1", "true", "yes", "on"}

    @property
    def code_graph_enabled(self) -> bool:
        """When True, agents get code_trace/code_search/code_impact tools."""
        return self.code_graph_enabled_raw in {"1", "true", "yes", "on"}

    @property
    def browserbase_configured(self) -> bool:
        """True when a Browserbase key is present — the low-RAM remote path."""
        return bool(self.browserbase_api_key)

    @property
    def browserbase_connect_url(self) -> str:
        """CDP websocket endpoint for Browserbase, or '' when unconfigured.

        Carries the API key as a query parameter, so this value is a secret:
        never log it. Callers pass it straight to
        ``chromium.connect_over_cdp`` and nowhere else.
        """
        if not self.browserbase_api_key:
            return ""
        url = f"wss://connect.browserbase.com?apiKey={self.browserbase_api_key}"
        if self.browserbase_project_id:
            url += f"&projectId={self.browserbase_project_id}"
        return url

    @property
    def ollama_reasoning_effort_value(self) -> str:
        """Validated `reasoning_effort` for Ollama thinking models, or ``""``.

        Returns one of ``"high"`` / ``"medium"`` / ``"low"`` when
        ``OLLAMA_REASONING_EFFORT`` is set to a valid value, else ``""``
        (meaning: don't send the field — keep Ollama's own auto-enable
        behaviour)."""
        v = self.ollama_reasoning_effort
        return v if v in ("high", "medium", "low") else ""

    @property
    def role_reasoning_effort_enabled(self) -> bool:
        """False only when an operator switched the per-role effort tiers off."""
        return self.role_reasoning_effort_enabled_raw.strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }

    @property
    def is_nemotron_thinking_enabled(self) -> bool:
        """True when Nemotron 3 models should keep their default thinking mode."""
        return self.nemotron_thinking in {"1", "true", "yes", "on"}

    @property
    def anthropic_default_effort_value(self) -> str:
        """Validated effort level for Anthropic adaptive-thinking models, or ``""``.

        Returns one of ``"low"`` / ``"medium"`` / ``"high"`` / ``"xhigh"`` /
        ``"max"`` when ``ANTHROPIC_DEFAULT_EFFORT`` is set to a valid value, else
        ``""`` (meaning: don't send output_config.effort — let the model decide).
        Mirrors Claude Code's ``maxEffortLevel`` concept (Week 37, Sept 2026)."""
        v = self.anthropic_default_effort
        return v if v in ("low", "medium", "high", "xhigh", "max") else ""

    @property
    def anthropic_thinking_budget(self) -> int:
        """Extended-thinking token budget for older Anthropic non-adaptive
        models (e.g. claude-3.7-sonnet). Zero = off.

        Read live rather than cached at ``__init__`` time: callers (and
        tests) monkeypatch ``ANTHROPIC_THINKING_BUDGET`` per-request/per-test,
        and a `Settings()` singleton created once at import time would go
        stale otherwise."""
        return _env_int("ANTHROPIC_THINKING_BUDGET", 0)

    @property
    def is_agency_ceo_enabled(self) -> bool:
        return self.agency_ceo_enabled == "true"

    @property
    def is_agency_auto_triage_enabled(self) -> bool:
        return self.agency_auto_triage in {"1", "true", "yes", "on"}

    @property
    def is_triage_approve_trends_enabled(self) -> bool:
        return self.agency_triage_approve_trends in {"1", "true", "yes", "on"}

    def sam_avatar_visible_to(self, is_admin: bool) -> bool:
        """Whether the SAM floating avatar is shown to a user of this role."""
        if self.sam_avatar_enabled not in {"1", "true", "yes", "on"}:
            return False
        return is_admin or self.sam_avatar_scope == "all"

    @property
    def is_background_in_web(self) -> bool:
        return self.run_background_in_web == "true"

    @property
    def is_activation_required(self) -> bool:
        return self.activation_required == "true"

    @property
    def is_hermes_in_process(self) -> bool:
        return self.run_hermes_in_process == "true" and not self.is_testing

    @property
    def is_freellm_api_model_catalog_enabled(self) -> bool:
        """UNIT 8: when True, the catalog is mirrored to the DB + the
        ``GET /api/catalog/models`` endpoint is enabled. Advisory-only."""
        return self.freellm_api_model_catalog_enabled == "true"

    @property
    def is_freellm_catalog_router_included(self) -> bool:
        """When True, router-configured providers join the mirrored catalog."""
        return self.freellm_catalog_include_router in {"1", "true", "yes", "on"}

    @property
    def is_self_repo_auto_commit_enabled(self) -> bool:
        """When True, ship-code task types (portfolio_initiative / issue /
        quick_note) get auto_commit + repo context injected so agent changes
        reach git via a PR instead of being discarded. Rollback lever only —
        agent/autonomy_gate.py independently blocks direct writes to
        master/main and any agent-initiated merge regardless of this flag."""
        return self.self_repo_auto_commit_enabled == "true"

    @property
    def is_north_mini_code_default(self) -> bool:
        """When enabled, coding tasks may override the selected role model."""
        return self.north_mini_code_default == "true"


@lru_cache(maxsize=1)
def _get_settings() -> Settings:
    return Settings()


settings: Settings = _get_settings()
