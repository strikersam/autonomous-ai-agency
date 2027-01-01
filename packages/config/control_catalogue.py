"""packages/config/control_catalogue.py — the operator-facing controls.

The declarative table itself: which feature switches and multi-option settings
an operator may change from the dashboard, and what each one means. The types
live in :mod:`packages.config.control_specs`; the lookup and validation API
lives in :mod:`packages.config.control_registry`, which is what callers import.

What belongs here
-----------------
Switches and *choices* — "which agent runtime", "which brain", "is the CEO loop
on". Secrets (``*_API_KEY``, tokens, passwords) and infrastructure endpoints
(``MONGO_URL``, ``*_BASE_URL``) deliberately do **not** belong here: they stay
environment-only per the repository constitution, and this table is served to
the dashboard.

Contract
--------
Every ``key`` must be a real environment variable read somewhere in the Python
source. ``tests/test_platform_controls.py`` enforces that — a control describing
a switch that no code reads would be a lie in the UI.

``default`` is the *code* default: the value the reader falls back to when the
variable is unset. It is written as the env string that produces that behaviour
so the UI, the env, and the code all agree on one representation.

``live`` records whether a change takes effect without a process restart:

* ``live=True``  — the value is re-read from ``os.environ`` (or from the
  ``settings`` singleton, which :mod:`packages.config.control_overrides`
  re-initialises in place) at each use.
* ``live=False`` — the value is captured at import time or baked into a cached
  singleton, so the dashboard shows a "restart required" badge instead of
  pretending the change already landed.

File size
---------
This module is over the 800-line limit in AGENTS.md §8, and deliberately so. It
is one flat declarative table with no logic — every executable line moved to
``control_specs.py`` and ``control_registry.py``, which are both well inside the
limit. Cutting the table at a group boundary would not reduce any reader's
working set; it would only make "where is control X declared" a two-step
question. Revisit if logic ever accumulates here, which is exactly what the
limit exists to catch.
"""

from __future__ import annotations

from packages.config.control_specs import (
    ControlGroup,
    ControlOption,
    ControlSpec,
    KIND_CHOICE,
    KIND_NUMBER,
    KIND_TEXT,
    KIND_TOGGLE,
    RISK_HIGH,
    RISK_LOW,
    RISK_MEDIUM,
    _number,
    _toggle,
)

# ── Groups ────────────────────────────────────────────────────────────────────

GROUPS: tuple[ControlGroup, ...] = (
    ControlGroup(
        "agent_runtime",
        "Agent Runtimes",
        "Which execution backend runs agent work, and which runtimes are "
        "registered at all. Unavailable runtimes are skipped by the router and "
        "fall back to the internal agent — enabling one is never fatal.",
    ),
    ControlGroup(
        "brain_routing",
        "Brain & Model Routing",
        "Which LLM answers, in what order, and how aggressively results are cached.",
    ),
    ControlGroup(
        "autonomy",
        "Autonomy Loops",
        "The background engines that turn signals into work: the CEO loop, "
        "self-healing, trend watching, and self-repo shipping.",
    ),
    ControlGroup(
        "agent_loop",
        "Agent Loop Budgets",
        "Per-task limits for the plan → execute → verify loop.",
    ),
    ControlGroup(
        "governance",
        "Governance & Safety",
        "Policy evaluation, sandboxing, output filtering, and the paid-provider "
        "guard rails.",
    ),
    ControlGroup(
        "platform_ops",
        "Platform Operations",
        "Render platform monitoring and the operational-incident tracker.",
    ),
    ControlGroup(
        "integrations",
        "Integrations",
        "Telegram, voice, browser automation, and the published model catalogue.",
    ),
    ControlGroup(
        "observability",
        "Observability & Proxy",
        "Tracing plus the response-shaping switches on the OpenAI-compatible proxy.",
    ),
    ControlGroup(
        "gateway",
        "AI Gateway",
        "Hardening for the OpenAI-compatible proxy: request limits, token "
        "quotas, prompt policy and sanitising, usage metrics, upstream retries "
        "and the response cache. Every control is off (or 0) unless noted.",
    ),
)


# ── Shared option sets ────────────────────────────────────────────────────────

_RUNTIME_IDS: tuple[ControlOption, ...] = (
    ControlOption("internal_agent", "Internal Agent", "In-process plan → execute → verify loop. Always registered."),
    ControlOption("hermes", "Hermes", "Hermes coding sidecar (runs in-process on Render by default)."),
    ControlOption("e2b", "E2B Sandbox", "Firecracker micro-VM sandbox. Needs E2B_API_KEY."),
    ControlOption("docker_agent", "Docker Agent", "Containerised agent. Needs a Docker socket."),
    ControlOption("goose", "Goose", "Block's Goose CLI."),
    ControlOption("aider", "Aider", "Aider CLI, repo-editing focused."),
    ControlOption("opencode", "OpenCode", "OpenCode sidecar."),
    ControlOption("claude_code", "Claude Code", "Claude Code CLI runtime."),
    ControlOption("jcode", "JCode", "JCode runtime."),
    ControlOption("openhands", "OpenHands", "OpenHands runtime."),
    ControlOption("prime_agent", "Prime Agent", "Prime Agent runtime."),
    ControlOption("task_harness", "Task Harness", "Cross-harness task adapter."),
)

_AUTO = ControlOption("", "Auto (router decides)", "Leave unset — the routing policy picks.")

_TASK_ROUTE_OPTIONS: tuple[ControlOption, ...] = (_AUTO, *_RUNTIME_IDS)


# ── The catalogue ─────────────────────────────────────────────────────────────
#
# Ordering inside a group is the display order.

_AGENT_RUNTIME: tuple[ControlSpec, ...] = (
    ControlSpec(
        key="RUNTIME_DEFAULT",
        label="Default runtime",
        group="agent_runtime",
        kind=KIND_CHOICE,
        default="internal_agent",
        help=(
            "Runtime the router prefers for any task with no task-type override. "
            "Falls back to the internal agent whenever the choice is unavailable. "
            "Unset, the code default is the internal agent — or the Docker agent "
            "when the Docker runtime is enabled."
        ),
        options=_RUNTIME_IDS,
        live=True,
        risk=RISK_MEDIUM,
    ),
    ControlSpec(
        key="RUNTIME_CODE_GENERATION",
        label="Runtime for code generation",
        group="agent_runtime",
        kind=KIND_CHOICE,
        default="",
        help="Overrides the default runtime for code-generation tasks only.",
        options=_TASK_ROUTE_OPTIONS,
        live=True,
    ),
    ControlSpec(
        key="RUNTIME_CODE_REVIEW",
        label="Runtime for code review",
        group="agent_runtime",
        kind=KIND_CHOICE,
        default="",
        help="Overrides the default runtime for code-review tasks only.",
        options=_TASK_ROUTE_OPTIONS,
        live=True,
    ),
    ControlSpec(
        key="RUNTIME_REPO_EDITING",
        label="Runtime for repo editing",
        group="agent_runtime",
        kind=KIND_CHOICE,
        default="",
        help="Overrides the default runtime for repo-editing tasks only.",
        options=_TASK_ROUTE_OPTIONS,
        live=True,
    ),
    ControlSpec(
        key="RUNTIME_GIT_OPS",
        label="Runtime for git operations",
        group="agent_runtime",
        kind=KIND_CHOICE,
        default="",
        help="Overrides the default runtime for git-operation tasks only.",
        options=_TASK_ROUTE_OPTIONS,
        live=True,
    ),
    _toggle(
        "WEB_REACH_ENABLED",
        "Agent web access",
        "governance",
        "true",
        "Master switch for the agent web tools (fetch_url, youtube_transcript, "
        "web_search, fetch_rss, browse_page). When off they refuse every call "
        "and are left out of the agent's tool prompt.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "WEB_REACH_EGRESS_IDENTITY_GUARD",
        "Refuse agent requests carrying an operator email",
        "governance",
        "false",
        "Refuse any agent web request whose URL, search query or body contains an "
        "address listed in OPERATOR_EMAILS, before the request leaves the process. "
        "Off by default, and inert while OPERATOR_EMAILS is empty. The refusal is "
        "generic and emits a safety_event without the address.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "AGENT_DELEGATION_ENABLED",
        "Agent-to-agent delegation",
        "governance",
        "false",
        "Lets an executing agent hand work to a specialist through the task "
        "store (delegate_to_specialist) and check back later (check_delegation). "
        "Outward-facing work still parks for approval. When off both tools refuse "
        "and are left out of the agent's tool prompt.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _number(
        "AGENT_DELEGATION_MAX_PER_SESSION",
        "Max delegations per agent session",
        "governance",
        "5",
        "How many tasks one parent agent session may delegate to specialists.",
        live=True,
        maximum=100,
    ),
    _toggle(
        "AGENT_CODE_MODE_ENABLED",
        "Agent Code Mode (run_code)",
        "governance",
        "true",
        "Lets the executing agent batch several read-only lookups into one small "
        "program (run_code) instead of one model call per tool, so intermediate "
        "results stay out of the prompt. Programs are interpreted, never executed; "
        "every inner call still passes the governance gate. When off, run_code is "
        "left out of the agent's tool prompt and refused.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _number(
        "AGENT_CODE_MODE_HOLDOUT_PERCENT",
        "Code Mode measurement holdout (%)",
        "governance",
        "10",
        "Share of agent steps run without run_code, chosen by a stable hash of "
        "session and step, as the comparison group for GET "
        "/api/admin/agent/code-mode/metrics. 0 gives every step run_code and "
        "stops the comparison.",
        live=True,
        maximum=100,
    ),
    _toggle(
        "AGENT_CODE_MODE_COMPACT_CATALOG",
        "Code Mode compact tool index",
        "governance",
        "false",
        "While Code Mode is on, give the executor a one-line tool index instead of "
        "the full tool catalogue; it looks arguments up with tools.describe() inside "
        "run_code. Cuts prompt size; compare on the Code Mode metrics before keeping it.",
        live=True,
        risk=RISK_LOW,
    ),
    _toggle(
        "AGENT_CODE_MODE_MCP_ENABLED",
        "Code Mode: read-only MCP servers",
        "governance",
        "true",
        "Lets run_code programs call read-only tools of configured MCP servers "
        "(mcp.render.list_services(), ...). Only tools annotated read-only, or "
        "list_/get_ tools not marked destructive, are reachable; results are redacted.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "AGENT_CODE_MODE_OPENAPI_ENABLED",
        "Code Mode: OpenAPI connectors",
        "governance",
        "true",
        "Lets run_code programs call GET operations of the APIs declared in "
        "config/code_mode_openapi.yaml (api.<name>.call(...)). URLs are SSRF-checked, "
        "redirects refused, tokens stay server-side.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "AGENT_CODE_MODE_SNIPPETS_ENABLED",
        "Code Mode: saved programs",
        "governance",
        "true",
        "Lets agents save a run_code program (save_snippet) and re-run it by name "
        "(snippets.run) with the same limits and read-only reach.",
        live=True,
        risk=RISK_LOW,
    ),
    _toggle(
        "AGENT_CODE_MODE_WRITES_ENABLED",
        "Code Mode: writes behind approval",
        "governance",
        "false",
        "Lets a run_code program propose edit_file/write_file calls (at most 5). Each is "
        "applied only after the syntax and safety checks, the Verifier, and a human approval "
        "in the Approvals queue; an unanswered approval expires and is denied.",
        live=True,
        risk=RISK_HIGH,
    ),
    _toggle(
        "CODE_MODE_MCP_SERVER_ENABLED",
        "Agency API as a Code Mode MCP server",
        "governance",
        "true",
        "Serves POST /api/code-mode/mcp: two MCP tools (search, execute) that reach the "
        "agency API from a program, GET only, with the caller's own permissions. "
        "Off: the endpoint answers 404.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "RUNTIME_EXTERNAL_DISABLED",
        "Register no external runtimes",
        "agent_runtime",
        "false",
        "Master off-switch. When on, only the internal agent (plus anything "
        "explicitly enabled below) is registered — useful on a constrained host "
        "where health polling is unwanted.",
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "RUNTIME_HERMES_ENABLED",
        "Hermes runtime",
        "agent_runtime",
        "true",
        "Register the Hermes adapter. On by default unless external runtimes are disabled.",
    ),
    _toggle(
        "RUN_HERMES_IN_PROCESS",
        "Run Hermes in this process",
        "agent_runtime",
        "true",
        "Host the Hermes server on port 8100 inside the web process, so one "
        "free-tier service covers both.",
    ),
    _toggle(
        "RUNTIME_GOOSE_ENABLED",
        "Goose runtime",
        "agent_runtime",
        "true",
        "Register the Goose adapter. On by default unless external runtimes are disabled.",
    ),
    _toggle(
        "RUNTIME_AIDER_ENABLED",
        "Aider runtime",
        "agent_runtime",
        "true",
        "Register the Aider adapter. On by default unless external runtimes are disabled.",
    ),
    _toggle("RUNTIME_OPENCODE_ENABLED", "OpenCode runtime", "agent_runtime", "false", "Register the OpenCode adapter."),
    _toggle(
        "RUNTIME_CLAUDE_CODE_ENABLED",
        "Claude Code runtime",
        "agent_runtime",
        "false",
        "Register the Claude Code adapter.",
    ),
    _toggle("RUNTIME_JCODE_ENABLED", "JCode runtime", "agent_runtime", "false", "Register the JCode adapter."),
    _toggle(
        "RUNTIME_OPENHANDS_ENABLED",
        "OpenHands runtime",
        "agent_runtime",
        "false",
        "Register the OpenHands adapter.",
    ),
    _toggle(
        "RUNTIME_PRIME_AGENT_ENABLED",
        "Prime Agent runtime",
        "agent_runtime",
        "false",
        "Register the Prime Agent adapter.",
    ),
    _toggle("RUNTIME_DOCKER_ENABLED", "Docker runtime", "agent_runtime", "false", "Register the Docker agent adapter."),
    _toggle(
        "RUNTIME_E2B_ENABLED",
        "E2B sandbox runtime",
        "agent_runtime",
        "false",
        "Register the E2B adapter explicitly. It also auto-registers whenever "
        "E2B_API_KEY is set and E2B is not switched off.",
        requires=("E2B_API_KEY",),
    ),
    _toggle(
        "TASK_HARNESS_ENABLED",
        "Task harness runtime",
        "agent_runtime",
        "false",
        "Register the cross-harness task adapter.",
    ),
    _toggle(
        "TASK_HARNESS_REQUIRED",
        "Require the task harness",
        "agent_runtime",
        "false",
        "Fail internal-agent execution rather than proceeding without the harness.",
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "RUNTIME_NEVER_PAID",
        "Never use paid providers",
        "agent_runtime",
        "false",
        "Hard cost ceiling: the runtime router refuses any provider that bills.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "RUNTIME_REQUIRE_APPROVAL",
        "Require approval before paid escalation",
        "agent_runtime",
        "false",
        "A human must approve before the router escalates to a paid provider.",
        live=True,
    ),
    _number(
        "RUNTIME_MAX_PAID_ESCALATIONS",
        "Max paid escalations per day",
        "agent_runtime",
        "0",
        "Ceiling on paid-provider escalations in a 24h window. 0 means none.",
        live=True,
        maximum=1000,
    ),
    _number(
        "RUNTIME_HEALTH_POLL_SEC",
        "Runtime health poll interval (s)",
        "agent_runtime",
        "30",
        "How often each registered runtime is probed for availability.",
        minimum=5,
        maximum=3600,
    ),
)

_BRAIN_ROUTING: tuple[ControlSpec, ...] = (
    ControlSpec(
        key="BRAIN_PREFERENCE",
        label="Brain preference",
        group="brain_routing",
        kind=KIND_CHOICE,
        default="nvidia",
        help="Which brain the resolver reaches for first. Local choices skip the cloud chain entirely.",
        options=(
            ControlOption("nvidia", "NVIDIA NIM (cloud, free)", "Always-on free tier. The production default."),
            ControlOption("auto", "Auto", "Let provider priority decide."),
            ControlOption("ollama", "Ollama (local)", "Prefer local inference. Needs OLLAMA_BASE."),
            ControlOption("colibri", "Colibri (local GLM)", "Local JustVugg/colibri on :8081. Needs COLIBRI_URL."),
            ControlOption("local-brain", "Local brain (llama-server)", "llama-server on :8072. Needs LOCAL_BRAIN_URL."),
        ),
        live=True,
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "MODEL_AUTO_HEAL_ENABLED",
        "Replace retired models automatically",
        "brain_routing",
        "true",
        "When a provider retires a model, the saved brain config and provider "
        "defaults move to a live model on that provider. A model counts as retired "
        "when it answers 404/410 on 2 real calls and has dropped out of the "
        "provider's own model list, or on 3 such calls in 6 hours even while still "
        "listed. Applies to every provider. Off: a retired model stays configured "
        "until changed by hand.",
        live=True,
    ),
    _number(
        "PROVIDER_AUTO_DISABLE_REPROBE_HOURS",
        "Auto-disabled provider re-probe (hours)",
        "brain_routing",
        "6",
        "A provider switched off automatically for an invalid or expired key "
        "(HTTP 401/403) is probed once again after this many hours, so a rotated "
        "key or a transient auth outage does not leave it out of the brain chain "
        "for good. A provider you switch off by hand is never re-probed. "
        "0: switched off until you switch it back on by hand.",
        live=True,
        minimum=0,
        maximum=720,
    ),
    _number(
        "PROVIDER_FUNDS_QUARANTINE_HOURS",
        "Out-of-credit provider quarantine (hours)",
        "brain_routing",
        "24",
        "A provider that answers 'needs credits / payment' (HTTP 402, or a refusal "
        "naming credit, billing or payment) is taken out of the brain chain for this "
        "many hours, shown on the doctor and Providers screen with the time it "
        "returns, then probed once again. Daily free quotas and rate limits are not "
        "affected; they keep their short cooldowns. 0: switched off until you switch "
        "it back on by hand. Also governs the Browserbase 'browser minutes' limit.",
        live=True,
        minimum=0,
        maximum=720,
    ),
    ControlSpec(
        key="DENIED_MODEL_IDS",
        label="Denied model ids",
        group="brain_routing",
        kind=KIND_TEXT,
        default="",
        help=(
            "Comma-separated model ids that are never dispatched, on any provider "
            "(globs allowed, e.g. claude-opus-*). Routing falls through to the next "
            "allowed model. Empty denies nothing."
        ),
        live=True,
        risk=RISK_MEDIUM,
    ),
    ControlSpec(
        key="LLM_ROUTING_STRATEGY",
        label="Provider routing strategy",
        group="brain_routing",
        kind=KIND_CHOICE,
        default="priority",
        help="How the traffic director orders candidate providers for each call.",
        options=(
            ControlOption("priority", "Strict priority", "Always try providers in configured order."),
            ControlOption("weighted-shuffle", "Weighted shuffle", "Randomised, weighted by priority."),
            ControlOption("least-busy", "Least busy", "Prefer the provider with the fewest in-flight calls."),
            ControlOption("usage-based", "Usage based", "Spread load against each provider's rate limit."),
            ControlOption("latency-based", "Latency based", "Prefer the provider that has been fastest recently."),
        ),
        live=True,
        risk=RISK_MEDIUM,
    ),
    ControlSpec(
        key="ROLE_REASONING_EFFORT_ENABLED",
        label="Per-role reasoning effort",
        group="brain_routing",
        kind=KIND_TOGGLE,
        default="true",
        help=(
            "Give each agent role its own Ollama reasoning_effort: planner and judge "
            "high, executor and verifier medium. Order, highest first: an explicit "
            "per-role value saved on the Brain card, then OLLAMA_REASONING_EFFORT (a "
            "global pin of low applies to every role), then the built-in map. When "
            "off, only the single global pin applies. The opt-in LLM_ROUTER_ENABLED "
            "path still uses the global pin only."
        ),
        live=True,
        risk=RISK_LOW,
    ),
    ControlSpec(
        key="OLLAMA_REASONING_EFFORT",
        label="Ollama thinking effort",
        group="brain_routing",
        kind=KIND_CHOICE,
        default="",
        help=(
            "Pins interleaved thinking for thinking-capable Ollama models. "
            "Unset keeps Ollama's own auto-enable behaviour."
        ),
        options=(
            ControlOption("", "Auto (Ollama decides)", "Recommended — the field is not sent."),
            ControlOption("high", "High", ""),
            ControlOption("medium", "Medium", ""),
            ControlOption("low", "Low", ""),
        ),
        live=True,
    ),
    ControlSpec(
        key="ANTHROPIC_DEFAULT_EFFORT",
        label="Anthropic default effort",
        group="brain_routing",
        kind=KIND_CHOICE,
        default="",
        help=(
            "Default effort level sent as output_config.effort on every "
            "Anthropic adaptive-thinking call (Opus 5.5, Fable 5, Mythos, "
            "Sonnet 5…). Unset lets the model decide. Mirrors Claude Code's "
            "maxEffortLevel setting (introduced Week 37, September 2026). "
            "Per-request effort from the caller still overrides this."
        ),
        options=(
            ControlOption("", "Auto (model decides)", "Recommended — the field is not sent."),
            ControlOption("low", "Low", "Minimal reasoning. Fastest and cheapest."),
            ControlOption("medium", "Medium", "Balanced reasoning depth."),
            ControlOption("high", "High", "Extended reasoning for complex tasks."),
            ControlOption("xhigh", "Extra-high", "Maximum effort for hardest tasks."),
            ControlOption("max", "Max", "Exhaustive reasoning; highest cost."),
        ),
        live=True,
        requires=("ANTHROPIC_API_KEY",),
    ),
    _toggle(
        "NEMOTRON_THINKING",
        "Nemotron thinking mode",
        "brain_routing",
        "false",
        "Let Nemotron 3 models (the default free NVIDIA brain) think before "
        "answering. Off is several times faster and keeps agent runs inside "
        "the task timeout; turn on only for quality over speed.",
        live=True,
    ),
    ControlSpec(
        key="PROVIDER_PRIVACY_MODE",
        label="Inference privacy mode",
        group="brain_routing",
        kind=KIND_CHOICE,
        default="local_first_free_cloud",
        help=(
            "Which model providers any LLM call may reach, for every surface "
            "(chat, CEO, agents, scheduled loops, recovery). Local only: no model "
            "request leaves your machines. Local first + free cloud: local models "
            "first, then providers whose free tier is verified in "
            "config/llm/billing.yaml. Explicit paid: every provider, still subject "
            "to 'Allow paid brains'. An unknown value fails closed to local only. "
            "Local only on a cloud deploy with no local model refuses every call."
        ),
        options=(
            ControlOption("local_only", "Local only",
                          "Local inference only; nothing leaves the machine."),
            ControlOption("local_first_free_cloud", "Local first + free cloud",
                          "Default. Local models first, then verified free cloud tiers. Never paid."),
            ControlOption("explicit_paid", "Explicit paid",
                          "Every provider; paid ones still need 'Allow paid brains'."),
        ),
        live=True,
        risk=RISK_HIGH,
    ),
    _number(
        "LOCAL_MODEL_MAX_CONCURRENCY",
        "Local model concurrency",
        "brain_routing",
        "2",
        "Requests in flight to one local inference server (Ollama, llama-server, "
        "LM Studio, vLLM). Extra requests wait their turn instead of timing out.",
        live=True,
        minimum=1,
        maximum=64,
    ),
    _toggle(
        "ALLOW_PAID_BRAIN",
        "Allow paid brains",
        "brain_routing",
        "false",
        "Permit the resolver to select a billed model (Anthropic / Bedrock Claude).",
        live=True,
        risk=RISK_HIGH,
        requires=("ANTHROPIC_API_KEY",),
    ),
    _toggle(
        "BEDROCK_DISABLED",
        "Bedrock kill switch",
        "brain_routing",
        "true",
        "Block every call to Amazon Bedrock, whatever the other switches or AWS "
        "credentials say. On by default because Bedrock bills the AWS account "
        "directly. Turn it off only to use Bedrock on purpose.",
        live=True,
        risk=RISK_HIGH,
    ),
    _toggle(
        "BEDROCK_BRAIN_ENABLED",
        "Bedrock brain (AWS credit)",
        "brain_routing",
        "false",
        "Add Amazon Bedrock gpt-oss to the agent brain's providers. Billed to "
        "the AWS account; runs without opening the Anthropic API. Takes effect "
        "on restart.",
        risk=RISK_HIGH,
        requires=("AWS_BEARER_TOKEN_BEDROCK",),
    ),
    _toggle(
        "NORTH_MINI_CODE_DEFAULT",
        "Allow North Mini Code to override role models",
        "brain_routing",
        "false",
        "Optional coding-model override. Off keeps the model selected for each "
        "agent role in Brain settings.",
        live=True,
    ),
    _toggle(
        "INCLUDE_LOCAL_FALLBACK",
        "Include local fallback in the chain",
        "brain_routing",
        "false",
        "Append local Ollama to the cloud fallback chain. Off in production, where there is no local model.",
    ),
    _toggle(
        "ROUTER_HEALTH_CHECK_ENABLED",
        "Provider health checks",
        "brain_routing",
        "true",
        "Probe providers so unhealthy ones are demoted before a user call hits them.",
        live=True,
    ),
    _toggle(
        "CIRCUIT_BREAKER_ENABLED",
        "Circuit breaker",
        "brain_routing",
        "true",
        "Trip a provider out of rotation after repeated failures instead of retrying into the wall.",
    ),
    _toggle(
        "RESPONSE_CACHE_ENABLED",
        "Response cache",
        "brain_routing",
        "true",
        "Cache identical completions to cut duplicate spend and latency.",
    ),
    _toggle(
        "PROMPT_CACHE_ENABLED",
        "Prompt cache",
        "brain_routing",
        "true",
        "Reuse prefix computation across calls that share a system prompt.",
    ),
    _toggle(
        "ANTHROPIC_PROMPT_CACHING",
        "Anthropic prompt caching",
        "brain_routing",
        "true",
        "Send cache-control breakpoints on Anthropic calls.",
        requires=("ANTHROPIC_API_KEY",),
    ),
    _toggle(
        "HARNESS_ROUTING_ENABLED",
        "Harness-aware routing",
        "brain_routing",
        "true",
        "Route by which coding harness issued the request.",
    ),
    _toggle(
        "STEERLM_ENABLED",
        "SteerLM steering",
        "brain_routing",
        "false",
        "Apply SteerLM attribute steering to supported NVIDIA models.",
    ),
    _toggle(
        "KIMI_BRIDGE_ENABLED",
        "Kimi bridge provider",
        "brain_routing",
        "false",
        "Register the Kimi bridge as an extra provider.",
    ),
    ControlSpec(
        key="KIMI_BRIDGE_MODE",
        label="Kimi bridge mode",
        group="brain_routing",
        kind=KIND_CHOICE,
        default="endpoint",
        help="How the Kimi bridge reaches Kimi.",
        options=(
            ControlOption("endpoint", "HTTP endpoint", "Talk to a bridge server over HTTP. Needs KIMI_BRIDGE_URL."),
            ControlOption("browser", "Browser driver", "Drive a real browser. Also needs KIMI_BRIDGE_BROWSER=true."),
        ),
    ),
    _number(
        "PROVIDER_COOLDOWN_SECONDS",
        "Provider cooldown (s)",
        "brain_routing",
        "30",
        "How long a failed provider sits out before it is retried.",
        minimum=1,
        maximum=3600,
    ),
    _number(
        "BRAIN_WATCHDOG_MAX_FAILURES",
        "Brain watchdog failure threshold",
        "brain_routing",
        "3",
        "Consecutive failures before the watchdog fails the brain over.",
        minimum=1,
        maximum=100,
    ),
)

_AUTONOMY: tuple[ControlSpec, ...] = (
    _toggle(
        "AGENCY_KILL_SWITCH",
        "Kill switch — halt all autonomous work",
        "autonomy",
        "false",
        "On: scheduled jobs do not fire, cron ticks do nothing, workflow runs are "
        "refused, agent commits are skipped and agent LLM calls fail. Human proxy "
        "and dashboard traffic keep working. Takes effect on the next check, "
        "mid-run included. Turn off here to resume; nothing turns it off automatically.",
        live=True,
        risk=RISK_HIGH,
    ),
    _toggle(
        "AGENCY_FULL_AUTONOMY",
        "Full autonomy — work and merge without asking me",
        "autonomy",
        "true",
        "On: a pull request the independent verifier passed merges itself once every check is "
        "green, an outside idea judged useful is built, work the verifier fails goes back to the "
        "agent with the findings, and an agency idea the reviewer rejects is closed as Won't Do, "
        "unless you added or commented on it. "
        "Off: those wait for you. Either way, changes to protected files (access, secrets, "
        "deployment, spending, the verifier itself; see config/autonomy.yaml) wait "
        "for you, and so do tasks that look like they spend money. Tasks that touch secrets, "
        "delete data, deploy or write outside are decided by the reviewer while this and \"Verifier "
        "clears the review queue\" are on, and by you otherwise. "
        "A pull request already queued "
        "to merge when you turn this off still merges. To stop everything, use the kill switch.",
        live=True,
        risk=RISK_HIGH,
    ),
    _toggle(
        "CEO_PLAYBOOK_ENFORCE",
        "CEO drops its own repeat-failing directives",
        "autonomy",
        "true",
        "The CEO learns from its results: a directive it invented that keeps failing or "
        "timing out is not reissued until newer evidence outweighs it (evidence halves "
        "every 14 days). Off keeps the learned beliefs in the CEO's prompt but dispatches "
        "everything. Owner-requested work is never dropped.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "AGENCY_CANARY_ENABLED",
        "Canary credential",
        "autonomy",
        "true",
        "Plants a decoy GitHub token (LEGACY_DEPLOY_TOKEN) in the agents' environment. "
        "If it ever appears in an agent's LLM request or outbound URL, that action is "
        "blocked and you get a Telegram alert. Takes effect on the next restart.",
        risk=RISK_LOW,
    ),
    _number(
        "AGENT_DAILY_KTOKENS_CAP",
        "Per-agent daily token cap (thousands)",
        "autonomy",
        "0",
        "Once one agent has used this many thousand tokens today (UTC), its next "
        "LLM call is refused until midnight UTC. 0 = unlimited. Counts are "
        "per process and reset on restart.",
        live=True,
        maximum=1_000_000,
        risk=RISK_MEDIUM,
    ),
    _number(
        "AGENT_USER_TOKENS_PER_DAY",
        "Per-user daily agent token cap",
        "autonomy",
        "0",
        "Once one user's agent runs have used this many tokens today (UTC), their next "
        "agent run is refused until midnight UTC. Counts every LLM call made on the "
        "user's behalf, for all users including admins. 0 = unlimited. Counts are "
        "per process and reset on restart.",
        live=True,
        maximum=1_000_000_000,
        risk=RISK_MEDIUM,
    ),
    _number(
        "AGENT_DAILY_USD_CAP",
        "Per-agent daily spend cap (USD)",
        "autonomy",
        "0",
        "Once one agent has spent this many dollars today (UTC), its next LLM call "
        "is refused until midnight UTC. Free-tier models cost $0 and never trip "
        "it. 0 = unlimited.",
        live=True,
        maximum=100_000,
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "AGENCY_CEO_ENABLED",
        "CEO orchestration loop",
        "autonomy",
        "true",
        "The CEO-coordinated multi-agent loop that decomposes and dispatches work.",
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "AGENCY_AUTO_TRIAGE",
        "CEO triage of parked tasks and alerts",
        "autonomy",
        "true",
        "Every few minutes the CEO approves parked tasks that don't need you, "
        "rejects parked duplicates, and turns error alerts on the bell into fix "
        "tasks. Tasks you gated on purpose (deploys, auth/secrets) are never "
        "touched, and code reaches master only through a pull request that passed "
        "the verifier and every check (see Full autonomy).",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "AGENCY_TRIAGE_APPROVE_TRENDS",
        "CEO triage approves trend code changes",
        "autonomy",
        "true",
        "Trend-scanner tasks that propose a code change are created waiting for "
        "approval. With this on, CEO triage approves them so an agent drafts the "
        "PR; whether that PR merges itself is decided by Full autonomy. Trend text "
        "comes from outside sources, so turn this off if you want to see those first.",
        live=True,
        risk=RISK_HIGH,
    ),
    _number(
        "AGENCY_AUTO_TRIAGE_EVERY_POLLS",
        "CEO triage interval (dispatcher polls)",
        "autonomy",
        "60",
        "Dispatcher polls between triage passes — 60 is about 5 minutes at the "
        "default 5-second poll. 0 disables triage.",
        live=True,
        minimum=0,
        maximum=10000,
    ),
    _toggle(
        "AGENCY_GATE_OUTWARD_FACING",
        "Ask before deploy / release work runs",
        "autonomy",
        "true",
        "Park deploy, release, runtime-change and external-write tasks for your "
        "Approve/Reject before the agent runs. Code-change tasks are not parked: "
        "their pull request merges only after the verifier and every check passed "
        "(see Full autonomy).",
        live=True,
        risk=RISK_HIGH,
    ),
    _toggle(
        "RUN_BACKGROUND_IN_WEB",
        "Run background services in the web process",
        "autonomy",
        "true",
        "Off only when a dedicated worker process runs the loops instead. Turning "
        "this off in a single-service deployment stops all autonomy.",
        risk=RISK_HIGH,
    ),
    ControlSpec(
        key="AGENCY_WORKFLOW_MODE",
        label="Workflow mode",
        group="autonomy",
        kind=KIND_CHOICE,
        default="orchestrator",
        help="Whether the golden-path orchestrator is enforced.",
        options=(
            ControlOption("orchestrator", "Orchestrator (enforced)", "Golden path only. The default."),
            ControlOption("legacy", "Legacy (permissive)", "Allow the old parallel dispatch paths, with warnings."),
        ),
        risk=RISK_MEDIUM,
    ),
    _number(
        "AGENCY_TICK_MINUTES",
        "CEO cycle interval (minutes)",
        "autonomy",
        "60",
        "How often the CEO loop assesses state and creates work — the single "
        "biggest driver of LLM call volume. Each tick runs an assessment and can "
        "materialise tasks, each of which then plans (more calls). On a free-tier "
        "brain (rate-limited / slow), a fast 5-minute cadence self-inflicts the "
        "provider serialization behind the `planning: TimeoutError` failures — "
        "raise this to make the agency calmer and let each call get through. "
        "Default 60: Render's free plan includes only 5 GB of outbound bandwidth a "
        "month (the workspace was suspended at 6.9 GB), so a calm cadence matters. "
        "Lower it once you have paid capacity. "
        "Takes effect on the next restart.",
        minimum=1,
        maximum=1440,
    ),
    _number(
        "AGENCY_CYCLE_TIMEOUT_SEC",
        "CEO cycle time limit (seconds)",
        "autonomy",
        "900",
        "How long one CEO cycle may take before it is cancelled and its new work "
        "is lost. A cycle makes a few brain calls, which can wait minutes each "
        "behind running tasks when the brain is a local model.",
        live=True,
        minimum=60,
        maximum=3600,
    ),
    _number(
        "AGENCY_MAX_OPEN_PRS",
        "Open agency pull requests before new work waits",
        "autonomy",
        "5",
        "While this many of the agency's own pull requests are open, it queues no "
        "work that would open another one. Fixes for failing tests and security go "
        "on. Pull requests that wait for you or are older than three days do not count. 0 = no limit.",
        live=True,
        minimum=0,
        maximum=50,
    ),
    _toggle(
        "AGENCY_DELIVERY_REVIEW",
        "CEO supervises delivery",
        "autonomy",
        "true",
        "Each cycle the CEO checks whether tasks reach Done and orders one repair of "
        "the cause that stops most of them. The daily digest carries the same facts.",
        live=True,
    ),
    _toggle("AGENCY_IMPROVEMENT_ENABLED", "Improvement loop", "autonomy", "true", "Continuous self-improvement engine."),
    _toggle("AGENCY_SELF_HEAL_ENABLED", "Self-healing loop", "autonomy", "true", "Diagnose and fix detected failures."),
    _toggle("AGENCY_LOG_MONITOR_ENABLED", "Log monitor loop", "autonomy", "true", "Watch logs and file work from them."),
    _toggle(
        "AGENCY_TREND_WATCH_ENABLED",
        "Trend watcher loop",
        "autonomy",
        "true",
        "Scheduled scan of public sources for relevant developments.",
    ),
    _toggle(
        "SELF_BOOTSTRAP_ENABLED",
        "Self-bootstrap",
        "autonomy",
        "true",
        "The platform onboards itself as a company on first boot.",
    ),
    _toggle(
        "SELF_REPO_AUTO_COMMIT_ENABLED",
        "Ship self-repo changes as PRs",
        "autonomy",
        "true",
        "Agent edits to this repo reach git as a branch + PR instead of being "
        "discarded. Direct pushes to master and self-merges stay blocked "
        "regardless of this switch.",
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "PORTFOLIO_MATERIALIZE_ENABLED",
        "Materialise portfolio initiatives",
        "autonomy",
        "true",
        "Turn portfolio initiatives into executable tasks.",
    ),
    _number(
        "PORTFOLIO_AUTO_MATERIALIZE_EVERY_POLLS",
        "Portfolio intake interval (dispatcher polls)",
        "autonomy",
        "60",
        "How often the agency turns top portfolio initiatives into tasks on its "
        "own — 60 is about five minutes at the default 5-second poll. The "
        "dispatcher also runs a pass whenever its queue is empty, so agents are "
        "not left idle while portfolio work remains. 0 turns both off (only the "
        "Portfolio board's refresh button and SAM then queue portfolio work).",
        live=True,
        minimum=0,
        maximum=100000,
    ),
    _number(
        "PORTFOLIO_MATERIALIZE_MAX",
        "Portfolio initiatives per intake",
        "autonomy",
        "3",
        "Highest-WSJF initiatives turned into tasks per pass. Raise it to burn "
        "down the backlog faster; each task plans and runs on the brain, so this "
        "drives LLM call volume.",
        live=True,
        minimum=1,
        maximum=50,
    ),
    _number(
        "PORTFOLIO_RETRY_MAX",
        "Portfolio retries before a human",
        "autonomy",
        "2",
        "How many times a portfolio task that FAILED is re-queued on its own "
        "before it waits for you. 0 never retries.",
        live=True,
        minimum=0,
        maximum=10,
    ),
    _toggle(
        "CEO_SUPERVISOR_ENABLED",
        "CEO supervisor",
        "autonomy",
        "true",
        "Sweep for stalled goals and re-drive them.",
    ),
    _toggle(
        "CEO_ESCALATION_ENABLED",
        "CEO escalation",
        "autonomy",
        "true",
        "Escalate a subtask that keeps failing instead of retrying forever.",
    ),
    _toggle(
        "CEO_LLM_DECOMPOSITION",
        "LLM task decomposition",
        "autonomy",
        "true",
        "Let the CEO use an LLM to split a directive into subtasks. On by "
        "default outside tests.",
    ),
    _toggle(
        "CEO_REQUIRE_TESTS_FOR_CODE",
        "Require tests for code subtasks",
        "autonomy",
        "true",
        "A code subtask is not accepted as done without tests.",
    ),
    _toggle("ISSUE_TRIAGE_ENABLED", "GitHub issue triage", "autonomy", "false", "Auto-triage inbound repo issues."),
    _toggle(
        "SESSION_RETRO_ENABLED",
        "Session retrospectives",
        "autonomy",
        "true",
        "Every hour, mine recent agent sessions for failures that keep repeating "
        "and file each one as an improvement issue for the fix pipeline. No LLM "
        "calls.",
        live=True,
    ),
    _toggle(
        "SELF_COMPANY_CONSOLIDATE_ENABLED",
        "Keep one platform company",
        "autonomy",
        "true",
        "At startup, merge every copy of the platform's own company (made under "
        "the frontend, backend or a worker's domain) into one: keep the best, "
        "delete the rest with their agents and schedules, connect the repo, "
        "rescan it and staff it with backend, frontend, devops, security, QA "
        "and data specialists. Only operator- or system-owned companies are "
        "touched.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "AGENT_MEMORY_ENABLED",
        "Agent memory",
        "autonomy",
        "true",
        "Each agency agent keeps notes from its own experience: its memory is "
        "added to every task instruction, and REMEMBER lines in its replies plus "
        "a record of each run are saved afterwards. No LLM calls.",
        live=True,
    ),
    _number(
        "AGENT_MEMORY_INDEX_LINES",
        "Memory index size (notes)",
        "autonomy",
        "40",
        "Most notes in the always-loaded index layer. Kept small: these cost "
        "tokens on every task; the rest are recalled only when relevant.",
        live=True,
        minimum=5,
        maximum=200,
    ),
    _number(
        "AGENT_MEMORY_RECALL_K",
        "Relevant notes recalled per task",
        "autonomy",
        "5",
        "How many task-relevant notes from the deeper memory store are added.",
        live=True,
        maximum=20,
    ),
    _toggle(
        "AGENT_DREAM_ENABLED",
        "Agent memory dreaming",
        "autonomy",
        "true",
        "Offline pass that checks each agent's notes against what actually "
        "happened in its recent runs: corrects or refutes wrong notes, merges "
        "duplicates, adds cross-run patterns, keeps the index small. One LLM "
        "call per agent with new runs, per cycle.",
        live=True,
    ),
    _number(
        "AGENT_DREAM_INTERVAL_MINUTES",
        "Dreaming interval (minutes)",
        "autonomy",
        "360",
        "Minimum time between dreaming cycles.",
        live=True,
        minimum=5,
        maximum=10080,
    ),
    _number(
        "AGENT_DREAM_MAX_AGENTS",
        "Agents dreamed per cycle",
        "autonomy",
        "5",
        "Cap on LLM calls per cycle; agents with the most new runs go first.",
        live=True,
        minimum=1,
        maximum=50,
    ),
    _toggle(
        "TREND_HERMES_DISPATCH_ENABLED",
        "Dispatch trend findings to Hermes",
        "autonomy",
        "false",
        "Trend-watcher findings become Hermes tasks.",
    ),
    _toggle(
        "TREND_COMPANY_SCOPING_ENABLED",
        "Scope trends per company",
        "autonomy",
        "true",
        "Filter trend findings against each company's profile.",
    ),
    _toggle("LOG_WATCHER_ENABLED", "Log watcher", "autonomy", "true", "Tail logs for error signatures."),
    _toggle("LOG_WATCHER_AUTO_FILE", "Log watcher files issues", "autonomy", "false", "File an issue on a detection."),
    _toggle(
        "LOG_WATCHER_AUTO_FIX",
        "Log watcher auto-fixes",
        "autonomy",
        "false",
        "Attempt an automatic fix on a detection.",
        risk=RISK_HIGH,
    ),
    _toggle(
        "AGENT_AUTO_PR_ENABLED",
        "Agents may open PRs",
        "autonomy",
        "false",
        "Allow the agent loop to open a pull request for its own changes.",
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "REPO_ALLOW_DIRECT_PUSH",
        "Allow direct pushes",
        "autonomy",
        "false",
        "Permit pushing straight to a branch instead of via a PR. Protected "
        "branches stay blocked by the autonomy gate.",
        risk=RISK_HIGH,
    ),
    _toggle(
        "EPHEMERAL_COMPANY_REAPER_ENABLED",
        "Ephemeral company reaper",
        "autonomy",
        "true",
        "Destroy non-admin companies once their TTL expires.",
    ),
)

_AGENT_LOOP: tuple[ControlSpec, ...] = (
    _number(
        "AGENT_MAX_STEPS",
        "Max steps per task",
        "agent_loop",
        "30",
        "Hard ceiling on plan → execute → verify iterations for one task.",
        live=True,
        minimum=1,
        maximum=200,
    ),
    _number(
        "AGENT_TIME_BUDGET_S",
        "Time budget per task (s)",
        "agent_loop",
        "0",
        "Wall-clock ceiling for one task. 0 means no budget.",
        live=True,
        maximum=86400,
    ),
    _number(
        "TASK_EXECUTION_TIMEOUT_SEC",
        "Task execution timeout (s)",
        "agent_loop",
        "600",
        "How long a dispatched task may run before it is abandoned.",
        live=True,
        minimum=30,
        maximum=86400,
    ),
    _number(
        "TASK_DISPATCH_CONCURRENCY",
        "Task dispatch concurrency",
        "agent_loop",
        "1",
        "How many tasks execute at once. Default 1: the free instance has 512 MB and "
        "0.15 vCPU, and every running task sends its prompts over the network "
        "(Render's free plan includes 5 GB of outbound bandwidth a month). Raise it "
        "on a larger instance.",
        minimum=1,
        maximum=64,
    ),
    _number(
        "TASK_SLOTS_PER_PROVIDER",
        "Tasks per usable provider",
        "agent_loop",
        "1",
        "Tasks each usable brain provider (on, not cooling down) runs at once. "
        "The dispatcher runs at most usable providers x this, and holds work "
        "when none is usable, so tasks wait instead of failing. 0 turns it off.",
        live=True,
        minimum=0,
        maximum=16,
    ),
    _number(
        "TASK_OUTAGE_WAIT_HOURS",
        "Wait for a brain provider (h)",
        "agent_loop",
        "72",
        "When no brain provider answers, a task stays queued and tries again every "
        "2 to 30 minutes for this long, without using up its retries. After that it "
        "is marked blocked.",
        live=True,
        minimum=1,
        maximum=720,
    ),
    _toggle(
        "TASK_RESUME_ENABLED",
        "Continue tasks from their last finished step",
        "agent_loop",
        "true",
        "A task cut short by an outage, its time limit or a restart keeps its plan and "
        "finished steps, and the next run goes on from there. Off: every run starts over.",
        live=True,
    ),
    _toggle(
        "TASK_QUEUE_BACKPRESSURE",
        "Queue backpressure",
        "agent_loop",
        "true",
        "Refuse new work when the queue is saturated rather than piling up.",
    ),
    _toggle(
        "AGENT_CHECKPOINT_ENABLED",
        "Step checkpointing",
        "agent_loop",
        "true",
        "Persist loop state so an interrupted task can resume.",
    ),
    _toggle(
        "AGENT_CONTEXT_WINDOW_ENABLED",
        "Context-window management",
        "agent_loop",
        "true",
        "Trim and summarise context so long tasks stay inside the model window.",
    ),
    _toggle(
        "AGENT_TOOL_OUTPUT_OFFLOAD",
        "Lossless tool-output offload",
        "agent_loop",
        "true",
        "Keep the full text of tool output the loop shortens and let the agent "
        "page it back in with read_tool_output. When off, shortened output is lost.",
        live=True,
    ),
    _number(
        "AGENT_OBSERVATION_MAX_CHARS",
        "Max characters per recent tool result",
        "agent_loop",
        "12000",
        "How much of each of the last few tool results (a whole file read, a long "
        "search) the agent shows the model verbatim; the rest stays retrievable with "
        "read_tool_output. Lower it for a local model with a small context window.",
        live=True,
        minimum=1000,
        maximum=1000000,
    ),
    _number(
        "AGENT_MAX_EXPLORE_CALLS",
        "Max inspection calls per step",
        "agent_loop",
        "15",
        "How many workspace-inspection calls (read a file, search the code) one "
        "step may make before it must write its change. Each is a model call, so "
        "on a slow local model 15 can take most of an hour per step; lower it "
        "(around 5) when the brain is a local model.",
        live=True,
        minimum=1,
        maximum=50,
    ),
    _toggle(
        "AGENT_CHAT_HISTORY_ENABLED",
        "Carry chat history into the loop",
        "agent_loop",
        "false",
        "Feed prior conversation turns to the agent as context.",
    ),
    _toggle(
        "AGENT_EMPIRICAL_VERIFY",
        "Empirical verification",
        "agent_loop",
        "true",
        "Before a step counts, byte-compile the changed Python files and run "
        "their matching tests (inside the E2B sandbox when one is attached). "
        "A reviewer's approval only marks a task done when these tests ran "
        "and passed (rule 49). Off: nothing executes and tasks wait for a person.",
        live=True,
    ),
    _number(
        "AGENT_EMPIRICAL_VERIFY_TIMEOUT",
        "Empirical verification timeout (seconds)",
        "agent_loop",
        "120",
        "How long one compile or test run may take before the step fails.",
        minimum=10,
        maximum=1200,
        live=True,
    ),
    _toggle(
        "AGENT_SANDBOX_INSTALL_DEPS",
        "Install project packages in the sandbox",
        "agent_loop",
        "true",
        "Before an agent's first test run in an E2B sandbox, install the project's "
        "requirements.txt there so the tests can import the code. Adds a one-time "
        "install (often a few minutes) per task. Off: tests that need project "
        "packages cannot run in the sandbox and the change waits for a person.",
        live=True,
    ),
    _toggle(
        "AGENT_UI_EVIDENCE",
        "Screenshot UI changes as proof",
        "agent_loop",
        "true",
        "When an agent changes a web page, open it in the browser (served from "
        "the E2B sandbox) and attach the screenshot to the task's verification "
        "report. A UI change without a screenshot is not marked done on its "
        "own; it waits for a person.",
        live=True,
    ),
    _toggle(
        "AGENT_CROSS_VERIFY_ENABLED",
        "Cross-model verification",
        "agent_loop",
        "false",
        "Have a second model check the first model's output. Doubles verify cost.",
    ),
    _toggle(
        "MEMORY_AUTOLOAD_ENABLED",
        "Autoload agent memory",
        "agent_loop",
        "true",
        "Inject relevant stored memories at the start of a run.",
    ),
    _toggle(
        "HARNESS_SPEC_ENABLED",
        "Harness spec injection",
        "agent_loop",
        "true",
        "Inject the workspace's standing instructions (.agency/harness.md) into "
        "the next planner prompt. Off stops reading the file; nothing is deleted.",
        live=True,
    ),
    _toggle(
        "HARNESS_SPEC_AUTO_REFINE",
        "Harness spec auto-refine",
        "agent_loop",
        "true",
        "After each run, promote lessons seen often enough into the harness spec "
        "and retire entries that later successes contradicted. Every entry cites "
        "the lesson behind it; no model decides what is written.",
        live=True,
    ),
    _number(
        "HARNESS_SPEC_MIN_HITS",
        "Harness spec promotion threshold",
        "agent_loop",
        "2",
        "How many times a failure lesson must repeat before it becomes a standing instruction.",
        live=True,
        minimum=1,
        maximum=20,
    ),
    _number(
        "HARNESS_SPEC_MAX_ENTRIES",
        "Harness spec max entries",
        "agent_loop",
        "40",
        "Standing instructions kept in the spec file; the oldest drop first.",
        live=True,
        minimum=1,
        maximum=200,
    ),
    _number(
        "HARNESS_SPEC_MAX_CHARS",
        "Harness spec prompt budget",
        "agent_loop",
        "1200",
        "Cap, in characters, on the spec block added to a prompt. Most-repeated lessons are kept first.",
        live=True,
        minimum=200,
        maximum=8000,
    ),
)

_GOVERNANCE: tuple[ControlSpec, ...] = (
    _toggle(
        "GOVERNANCE_ENABLED",
        "Governance layer",
        "governance",
        "true",
        "Evaluate and audit agent actions. Behaviour-neutral on its own — the "
        "policy file ships in observe mode; enforcement is a separate step.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    ControlSpec(
        key="GOVERNANCE_SANDBOX_BACKEND",
        label="Sandbox backend",
        group="governance",
        kind=KIND_CHOICE,
        default="auto",
        help="Where sandboxed agent actions execute.",
        options=(
            ControlOption("auto", "Auto-probe", "Try Docker, then E2B, then local. The default."),
            ControlOption("docker", "Docker", "Pin to Docker. Needs a Docker socket."),
            ControlOption("e2b", "E2B", "Pin to E2B micro-VMs. Needs E2B_API_KEY."),
            ControlOption("local", "Local", "Run in-process. No isolation — development only."),
        ),
        live=True,
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "GOVERNANCE_AUTO_APPROVE",
        "Auto-approve high-risk actions",
        "governance",
        "false",
        "Skip the human approval gate. Development only — every use is audited "
        "as resolved_by=auto-approve.",
        live=True,
        risk=RISK_HIGH,
    ),
    _toggle(
        "AGENCY_REVIEW_AUTOPILOT",
        "Verifier clears the review queue",
        "autonomy",
        "true",
        "Instead of waiting for you, a verifier works through the review queue every "
        "few minutes. Tasks waiting to run are approved unless the reviewer finds them "
        "sloppy (vague, contradictory, invented names, destructive); those stay for you "
        "with the reason as a comment. Finished tasks are completed only when the "
        "independent verifier passes them; others get one fresh run. Anything that looks like "
        "spending money always stays with you; so do deploys, releases, external writes and "
        "anything that touches secrets or deletes data while full autonomy is off. Off: everything waits for you again.",
        live=True,
        risk=RISK_HIGH,
    ),
    _toggle(
        "TASK_INDEPENDENT_VERIFIER",
        "Independent verifier for every runtime",
        "governance",
        "true",
        "When a runtime without its own reviewer (Claude Code, Hermes, Goose, Aider) "
        "finishes a task, a separate verifier checks out the pull request it opened "
        "in an E2B sandbox, runs the matching tests, screenshots changed pages with "
        "Browserbase and has a reviewer model judge the change. Off: such tasks wait "
        "for a person.",
        live=True,
    ),
    _toggle(
        "GOVERNANCE_BASELINE_ENFORCED",
        "Enforce baseline deny rules",
        "governance",
        "true",
        "The organization baseline in config/agent_policy.yaml denies actions no "
        "agent should take: reading credential files, cloud metadata and private "
        "network addresses, rm -rf /, curl piped to a shell. On: those block even "
        "while the policy is in observe mode. Off: observe mode records them and "
        "blocks nothing.",
        live=True,
        risk=RISK_HIGH,
    ),
    _toggle(
        "MCP_LOOPBACK_ONLY",
        "MCP server: local callers only",
        "governance",
        "true",
        "The in-process MCP server at /mcp-internal can run shell commands. On: "
        "it answers only requests from this machine (127.0.0.1 / ::1), so the "
        "bearer token is no longer the only thing between the internet and a "
        "shell. MCP_SERVER_BASE_URL must point at the loopback address. Off: any "
        "caller holding MCP_SECRET_TOKEN is served.",
        live=True,
        risk=RISK_HIGH,
    ),
    _toggle(
        "TASK_VERIFICATION_REQUIRED",
        "Independent verification before done",
        "governance",
        "true",
        "A task is marked done only after a verifier that did not do the work "
        "(the agent judge or a person) returns PASS, with a report of what was "
        "checked, what broke and what got fixed. Unverified work waits in review; "
        "a FAIL sends it back. Off: an agent's own success marks the task done.",
        live=True,
        risk=RISK_HIGH,
    ),
    _toggle(
        "VERIFICATION_POLICY_ENFORCED",
        "Evidence-driven verification",
        "governance",
        "true",
        "Each agent run ends with an evidence report: every check it ran, whether "
        "it passed, failed, could not run or timed out, judged against the "
        "acceptance criteria fixed before the work began. On: failed checks turn "
        "a reviewer's approval into a FAIL, missing or untrustworthy evidence "
        "keeps the task in review, and a verified high-risk change (auth, "
        "secrets, governance, deployment) waits for a person when full autonomy is off. Off: the "
        "report is recorded but does not change the verdict.",
        live=True,
        risk=RISK_HIGH,
    ),
    _toggle(
        "IMPROVEMENT_TEST_SCAN_ENABLED",
        "Improvement loop runs the test suite",
        "platform_ops",
        "false",
        "Let the improvement loop run the whole pytest suite inside the serving "
        "container to look for failing tests. Off by default: on a small instance "
        "it pinned the CPU for two minutes at every boot and every 6 hours and timed "
        "out without a result; CI already runs the suite on every pull request.",
        live=True,
    ),
    _toggle(
        "AGENCY_STATE_PERSISTENCE_ENABLED",
        "Durable shared state",
        "platform_ops",
        "true",
        "Persist the per-user daily token ledger, sticky approval grants and the "
        "tool-output offload store in the database so they survive restarts and "
        "hold across workers. Off: all three stay in process memory only.",
        live=True,
    ),
    _toggle(
        "GOVERNANCE_SESSION_GRANTS_ENABLED",
        "Sticky approval grants",
        "governance",
        "true",
        "Let an admin approve an action once for a whole agent session "
        "(same action, or any approval-gated action) so it is not asked again. "
        "Off: every approval-gated call asks, and approve ignores the scope.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _number(
        "GOVERNANCE_GRANT_TTL_S",
        "Approval grant lifetime (s)",
        "governance",
        "3600",
        "How long a session-scoped approval grant stays valid before the agent "
        "is asked again. Applies to new grants only; existing grants keep the "
        "lifetime they were issued with.",
        live=True,
        minimum=60,
        maximum=86400,
    ),
    _number(
        "GOVERNANCE_MAX_SANDBOXES",
        "Max concurrent sandboxes",
        "governance",
        "8",
        "Backpressure ceiling when many agents run at once.",
        live=True,
        minimum=1,
        maximum=256,
    ),
    _number(
        "GOVERNANCE_APPROVAL_TTL_S",
        "Approval timeout (s)",
        "governance",
        "300",
        "How long an agent waits on a human approval before the request is denied.",
        live=True,
        minimum=10,
        maximum=86400,
    ),
    _number(
        "GOVERNANCE_AUDIT_CAPACITY",
        "Audit ring-buffer size",
        "governance",
        "2000",
        "How far the dashboard can page back through the in-memory audit trail. "
        "The durable record is the structured log line.",
        live=True,
        minimum=100,
        maximum=100000,
    ),
    _toggle(
        "GUARDRAILS_ENABLED",
        "Input/output guardrails",
        "governance",
        "true",
        "Screen agent inputs and outputs against the guardrail rules.",
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "OUTPUT_FILTER_ENABLED",
        "Output filter",
        "governance",
        "true",
        "Redact and truncate model output before it leaves the process.",
    ),
    _toggle(
        "STRICT_OUTBOUND",
        "Strict outbound URL guard",
        "governance",
        "false",
        "Tighten the SSRF guard on agent-initiated fetches beyond the always-on "
        "private-address rejection.",
    ),
    _toggle(
        "E2B_ENABLED",
        "Sandboxes for tasks",
        "governance",
        "false",
        "Lets agents work in a sandbox instead of on the app's server. Also needs a "
        "provider that is set up: Hoody, Freestyle, Daytona, Instabox or E2B. As an "
        "environment variable, 'auto' means on as well.",
    ),
    ControlSpec(
        key="SANDBOX_PROVIDER",
        label="Sandbox providers",
        group="governance",
        kind=KIND_TEXT,
        default="auto",
        help=(
            "Ordered, comma-separated sandbox providers once sandboxing is on; "
            "each sandbox opens on the first that works and fails over to the "
            "next. Known, in auto order: hoody (HOODY_SSH_HOST + HOODY_SSH_KEY; "
            "containers on your own Hoody server over SSH), freestyle (FREESTYLE_API_KEY; free plan, "
            "200 vCPU-hours a month, never bills), daytona (DAYTONA_API_KEY; "
            "one-time $200 credit), instabox (INSTABOX_API_KEY; one free machine "
            "at a time), e2b (E2B_API_KEY). auto = every keyed provider in that "
            "order. Read when each sandbox opens."
        ),
        live=True,
    ),
    _number(
        "HOODY_MAX_SANDBOXES",
        "Hoody: sandboxes at once",
        "governance",
        "2",
        "How many agent sandboxes may run at once on your Hoody server. A task that "
        "finds every slot busy waits up to 2 minutes, then moves to the next sandbox "
        "provider; with none left it tries again a minute later. 0 = no "
        "cap. Read when each sandbox opens.",
        live=True,
        minimum=0,
        maximum=50,
    ),
    _toggle(
        "TASKS_ONLY_IN_SANDBOX",
        "Run tasks only in a sandbox",
        "governance",
        "true",
        "Once a sandbox server such as Hoody is set up, agents never run commands on the "
        "app's own server; only the last checks before a pull request do. When the sandbox cannot open, is lost or is full, the task "
        "waits and goes on from its last finished step. Off: it then runs on the app's "
        "server and uses its disk.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _number(
        "HOODY_SANDBOX_MEMORY_MB",
        "Hoody: memory per sandbox (MB)",
        "governance",
        "1024",
        "Memory cap of each Hoody sandbox; a job that needs more is killed. Keep this "
        "times the number of sandboxes at once below the server's free memory. Read "
        "when each sandbox opens.",
        live=True,
        minimum=128,
        maximum=65536,
    ),
    ControlSpec(
        key="AGENT_SANDBOX_MODE",
        label="Agent sandbox mode",
        group="governance",
        kind=KIND_CHOICE,
        default="",
        help="Alternate activation signal for sandboxed execution.",
        options=(
            ControlOption("", "Default", "Follow the sandbox backend setting above."),
            ControlOption("e2b", "E2B", "Force E2B micro-VMs. Needs E2B_API_KEY."),
        ),
        requires=("E2B_API_KEY",),
    ),
    _toggle(
        "ACTIVATION_REQUIRED",
        "Require activation",
        "governance",
        "true",
        "New users need an activation record before they can use the platform. "
        "Off for self-hosted single-operator installs.",
        risk=RISK_MEDIUM,
    ),
)

_PLATFORM_OPS: tuple[ControlSpec, ...] = (
    _toggle(
        "RUNS_LEDGER_ENABLED",
        "Durable run ledger",
        "platform_ops",
        "true",
        "Record every run, its timeline and each side effect (push, pull request, "
        "message) in the database, so a crashed run can be inspected and later "
        "resumed. Recording only: it changes no scheduling or execution decision.",
        live=True,
    ),
    _toggle(
        "RUNS_COMPOSITION_WORKER_ENABLED",
        "Run multi-step compositions in this process",
        "platform_ops",
        "false",
        "Start a composition worker with the background services: it claims queued "
        "multi-step workflow runs from the run store under a lease, runs them, parks "
        "them for approvals and provider waits without holding a worker, and (with "
        "'Resume runs after a crash' on) takes over runs whose worker died. Takes "
        "effect on restart.",
        live=False,
        risk=RISK_HIGH,
    ),
    _number(
        "RUNS_COMPOSITION_WORKER_POLL_SEC",
        "Composition worker scan interval (seconds)",
        "platform_ops",
        "5",
        "How often the composition worker looks for runnable runs. Takes effect on restart.",
        minimum=1,
        maximum=300,
        live=False,
    ),
    _toggle(
        "RUNS_RECOVERY_ENABLED",
        "Resume runs after a crash",
        "platform_ops",
        "false",
        "Let a worker take over a run whose lease expired (its process died), "
        "reconcile its side effects and resume it; a side effect with an unknown "
        "outcome parks the run for you. Off: such runs are left as they are.",
        live=True,
        risk=RISK_HIGH,
    ),
    _toggle(
        "AGENT_REPLAY_GUARD_ENABLED",
        "Do not repeat tool calls after a resume",
        "platform_ops",
        "false",
        "Record the agent's tool calls that change something (not reads) in the run "
        "ledger. When a crashed run is resumed, a call that already committed with "
        "the same arguments is skipped instead of repeated. A call that failed or "
        "was rejected is never skipped. Needs the run ledger; off keeps today's "
        "behaviour.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _number(
        "RUNS_LEASE_TTL_SEC",
        "Run lease lifetime (seconds)",
        "platform_ops",
        "600",
        "How long a run's lease lasts without a renewal. A run whose worker died "
        "can be taken over after this long. Generous by default: a blocked event "
        "loop must not cost a healthy task its lease.",
        live=True,
        minimum=10,
        maximum=3600,
    ),
    _number(
        "RUNS_LEASE_RENEW_SEC",
        "Run lease renewal interval (seconds)",
        "platform_ops",
        "60",
        "How often a live run renews its lease. Capped at a third of the lease lifetime.",
        live=True,
        minimum=1,
        maximum=1200,
    ),
    _number(
        "RUNS_OP_SKEW_SEC",
        "Side effect clock skew margin (seconds)",
        "platform_ops",
        "30",
        "Added to every side effect's deadline, so recovery never acts on an "
        "operation another worker may still be performing.",
        live=True,
        minimum=0,
        maximum=600,
    ),
    _number(
        "RUNS_MAX_ATTEMPTS",
        "Run attempts before dead letter",
        "platform_ops",
        "3",
        "How many attempts a crashed run gets in total. When recovery would start "
        "one more, the run is dead lettered and its task marked failed instead.",
        live=True,
        minimum=1,
        maximum=20,
    ),
    _number(
        "RUNS_RETRY_BACKOFF_BASE_SEC",
        "Recovered run backoff (seconds)",
        "platform_ops",
        "10",
        "Wait before a recovered run is queued again; doubles with each attempt, "
        "plus up to 25% random jitter. 0 queues it at once.",
        live=True,
        minimum=0,
        maximum=3600,
    ),
    _number(
        "RUNS_RECOVERY_TICK_SEC",
        "Run recovery check interval (seconds)",
        "platform_ops",
        "30",
        "How often the task dispatcher looks for crashed runs, parked parents whose "
        "children finished, and runs past their deadline (when recovery is on).",
        live=True,
        minimum=5,
        maximum=3600,
    ),
    _number(
        "RUNS_MAX_CHILDREN",
        "Child runs per parent run",
        "platform_ops",
        "16",
        "The most child runs one parent run may spawn when a composition fans out. "
        "A spawn past the cap is refused with an error and a run event.",
        live=True,
        minimum=1,
        maximum=500,
    ),
    _number(
        "RUNS_MAX_DEPTH",
        "Composition depth limit",
        "platform_ops",
        "4",
        "How many levels of child runs a root run may have. A spawn that would go "
        "deeper is refused with an error and a run event.",
        live=True,
        minimum=1,
        maximum=10,
    ),
    _number(
        "RUNS_MAX_PARALLEL",
        "Parallel child runs",
        "platform_ops",
        "4",
        "How many children of one fan out run at the same time; the rest wait for a slot.",
        live=True,
        minimum=1,
        maximum=64,
    ),
    _toggle(
        "ORCHESTRATOR_QUEUE_DURABLE",
        "Durable orchestrator queue",
        "platform_ops",
        "true",
        "Record each queued orchestrator run in the database and start it again after "
        "a restart, instead of losing it with the process. An entry that cannot be "
        "described as data is marked failed (lost_on_restart) so the loss is visible. "
        "On by default since the issue #2036 findings were fixed and verified. Off: no "
        "queue records, leases or restart re-dispatch (the in-memory queue); the "
        "queue's duplicate and stall requeue fixes still apply.",
        live=True,
    ),
    _toggle(
        "RUNS_DURABLE_APPROVALS",
        "Durable run approvals",
        "platform_ops",
        "true",
        "Store approvals for run actions in the database, bound to the exact action "
        "and target, with a wall clock expiry that denies. A restart keeps them. "
        "Off: no run action counts as approved, so releases and deploys stay blocked.",
        live=True,
    ),
    _number(
        "RUNS_ARTIFACT_MAX_BYTES",
        "Largest run artifact (bytes)",
        "platform_ops",
        "1048576",
        "Largest artifact a run may store. Larger content is refused, not truncated. "
        "Secrets are redacted from text and a binary artifact holding one is refused.",
        live=True,
        minimum=1024,
        maximum=8388608,
    ),
    _toggle(
        "RENDER_OPS_ENABLED",
        "Render ops loop",
        "platform_ops",
        "true",
        "Poll Render for build failures, OOM kills, and restarts — the platform "
        "view this process cannot see from its own logs. Dormant without RENDER_API_KEY.",
        live=True,
        requires=("RENDER_API_KEY",),
    ),
    _toggle(
        "RENDER_MCP_ALLOW_WRITES",
        "Allow Render write operations",
        "platform_ops",
        "false",
        "Permit mutating Render tools (trigger deploy, update environment, "
        "create resources). Default deny — a loop should not change a live "
        "service because a flag was left on.",
        live=True,
        risk=RISK_HIGH,
        requires=("RENDER_API_KEY",),
    ),
    _number(
        "RENDER_OPS_INTERVAL_SECONDS",
        "Render ops interval (s)",
        "platform_ops",
        "600",
        "How often the ops loop polls the Render API.",
        live=True,
        minimum=60,
        maximum=86400,
    ),
    _toggle(
        "ALTARE_OPS_ENABLED",
        "Altare ops loop",
        "platform_ops",
        "true",
        "Ask Altare whether the newest deploy failed or is stuck, and open a heal "
        "when it did. Read-only. Dormant without AGENCY_ALTARE_TOKEN.",
        live=True,
        requires=("AGENCY_ALTARE_TOKEN",),
    ),
    _toggle(
        "DEPLOY_CATCHUP_ENABLED",
        "Repeat dropped deploys",
        "platform_ops",
        "true",
        "When a merge is not live after ten minutes, ask the host to deploy it again. "
        "A rollback made in the host's console is left alone. Dormant without "
        "AGENCY_DEPLOY_HOOK_SECRET_URL.",
        live=True,
        requires=("AGENCY_DEPLOY_HOOK_SECRET_URL",),
    ),
    _toggle(
        "DEPLOY_WAIT_FOR_TASKS",
        "Deploy only when no task is running",
        "platform_ops",
        "false",
        "A merge waits until the running tasks are done; new tasks stay in the queue until the "
        "new version is up. First set 'When you push' to 'Do nothing' in Altare, or Altare "
        "deploys at once anyway. Dormant without AGENCY_DEPLOY_HOOK_SECRET_URL.",
        live=True,
        requires=("AGENCY_DEPLOY_HOOK_SECRET_URL",),
    ),
    _number(
        "DEPLOY_MAX_WAIT_MINUTES",
        "Longest wait for running tasks (minutes)",
        "platform_ops",
        "60",
        "With 'Deploy only when no task is running' on, a merge is deployed after this time even "
        "if a task still runs. That task then goes on from its last finished step.",
        live=True,
        minimum=1,
        maximum=720,
    ),
    _toggle(
        "WATCHDOG_ENABLED",
        "Uptime watchdog",
        "platform_ops",
        "true",
        "A watchdog outside the host checks the app every minute and starts or restarts it "
        "when it stops answering. Turn it off a few minutes before you stop the app on purpose.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _number(
        "MEMORY_RESTART_PERCENT",
        "Restart when memory stays above (%)",
        "platform_ops",
        "90",
        "When memory is still above this share of the host's limit after two cleanups, the "
        "watchdog restarts the app cleanly. 0 = never.",
        live=True,
        minimum=0,
        maximum=99,
    ),
    _toggle(
        "DISK_GUARD_ENABLED",
        "Disk protection",
        "platform_ops",
        "true",
        "Regularly deletes task folders that nothing uses any more, and holds back new "
        "tasks while the disk is nearly full. Off: only the cleanup at startup runs, and "
        "a full disk can stop the site.",
        live=True,
        risk=RISK_MEDIUM,
    ),
    _number(
        "DISK_GUARD_INTERVAL_SEC",
        "Disk cleanup interval (s)",
        "platform_ops",
        "600",
        "Seconds between two cleanups of leftover task folders.",
        live=True,
        minimum=60,
        maximum=86400,
    ),
    _number(
        "TASK_DISK_BUDGET_MB",
        "Disk space for task folders (MB)",
        "platform_ops",
        "5120",
        "The most all task folders together may use. Above it, new tasks are refused.",
        live=True,
        minimum=256,
        maximum=1048576,
    ),
    _number(
        "APP_DISK_LIMIT_MB",
        "Disk size of the hosting plan (MB)",
        "platform_ops",
        "0",
        "New tasks are held back once the app uses 85% of this. 0 = automatic: "
        "15360 (15 GB) on Altare, no limit elsewhere. Change it when you change plan.",
        live=True,
        minimum=0,
        maximum=104857600,
    ),
    _number(
        "ALTARE_OPS_INTERVAL_SECONDS",
        "Altare ops interval (s)",
        "platform_ops",
        "600",
        "How often the ops loop asks Altare.",
        live=True,
        minimum=60,
        maximum=86400,
    ),
    _number(
        "OPS_INCIDENT_THRESHOLD",
        "Incident threshold",
        "platform_ops",
        "4",
        "Repeats of one failure signature before an incident is filed. Higher is quieter.",
        live=True,
        minimum=1,
        maximum=100,
    ),
    _number(
        "OPS_INCIDENT_WINDOW_SECONDS",
        "Incident window (s)",
        "platform_ops",
        "1800",
        "Sliding window the threshold counts within.",
        live=True,
        minimum=60,
        maximum=86400,
    ),
    _number(
        "OPS_INCIDENT_COOLDOWN_SECONDS",
        "Incident cooldown (s)",
        "platform_ops",
        "21600",
        "How long one signature stays suppressed after it is filed.",
        live=True,
        minimum=60,
        maximum=604800,
    ),
    _number(
        "OPS_INCIDENT_MAX_PER_HOUR",
        "Max incidents per hour",
        "platform_ops",
        "3",
        "Anti-storm cap on filed incidents.",
        live=True,
        minimum=1,
        maximum=100,
    ),
    _number(
        "OPS_INCIDENT_LOOKBACK_MINUTES",
        "Incident log lookback (min)",
        "platform_ops",
        "20",
        "How far back Render logs are pulled when building incident evidence.",
        live=True,
        minimum=1,
        maximum=1440,
    ),
)

_INTEGRATIONS: tuple[ControlSpec, ...] = (
    _toggle(
        "RUN_TELEGRAM_BOT",
        "Telegram bot",
        "integrations",
        "true",
        "Run the Telegram control bot inside the web process. On by default, but "
        "it only starts when TELEGRAM_BOT_TOKEN is set — so an install with no "
        "token is already dormant.",
        requires=("TELEGRAM_BOT_TOKEN",),
    ),
    _toggle(
        "AUDIT_PAYMENTS_ENABLED",
        "Website audit payments (test mode)",
        "integrations",
        "false",
        "Take new orders and payments under Company, Paid audits. Test mode only: "
        "PayPal's sandbox or a simulated payment, never real money. Turning it off "
        "keeps finished reports and lets audits that are already paid finish.",
        live=True,
    ),
    _number(
        "AUDIT_PRICE_EUR",
        "Website audit price (EUR)",
        "integrations",
        "199",
        "Price of one website audit in the test checkout (Company, Paid audits). "
        "Existing orders keep the price they were opened with.",
        live=True,
        minimum=1,
        maximum=10_000,
    ),
    _toggle(
        "TELEGRAM_POLLER_DISABLED",
        "Disable Telegram polling",
        "integrations",
        "false",
        "Stop long-polling for updates — use when a webhook delivers them instead.",
    ),
    _toggle(
        "BOT_KEEPALIVE",
        "Bot keepalive",
        "integrations",
        "true",
        "Keep the bot task alive across transient network failures.",
    ),
    _toggle(
        "FREEBUFF_EMBEDDED",
        "FreeBuff embedded bot",
        "integrations",
        "false",
        "Host the FreeBuff bot in this process.",
    ),
    _toggle(
        "FREEBUFF_UNLIMITED",
        "FreeBuff unlimited quota",
        "integrations",
        "true",
        "Lift per-user quota on the FreeBuff surface.",
    ),
    _toggle(
        "SAM_AVATAR_ENABLED",
        "SAM floating avatar",
        "integrations",
        "true",
        "Show SAM as a floating avatar in the bottom-left corner of every screen, "
        "on desktop and mobile. Tap it to talk to SAM; admins can delegate tasks "
        "and run CEO triage from it.",
        live=True,
    ),
    ControlSpec(
        key="SAM_AVATAR_SCOPE",
        label="SAM avatar audience",
        group="integrations",
        kind=KIND_CHOICE,
        default="admins",
        help=(
            "Who sees the SAM avatar when it is on. Non-admins can chat and read "
            "alerts; delegating tasks and triage stay admin-only either way."
        ),
        options=(
            ControlOption("admins", "Admins only", "Only admin accounts see the avatar."),
            ControlOption("all", "All users", "Every signed-in user sees the avatar."),
        ),
        live=True,
    ),
    _toggle(
        "SAM_VOICE_IN_PROCESS",
        "SAM voice worker",
        "integrations",
        "false",
        "Run the LiveKit realtime voice worker in this process.",
        requires=("LIVEKIT_API_KEY",),
    ),
    _toggle(
        "BROWSER_AUTOMATION_ENABLED",
        "Browser automation",
        "integrations",
        "false",
        "Let agents drive a real browser (browse_page) to read JavaScript-rendered "
        "pages and verify deployed UIs. Low-RAM path: set BROWSERBASE_API_KEY "
        "(env-only) and the browser runs in Browserbase's cloud — this process "
        "never launches a local Chromium. Without a key it falls back to a local "
        "headless Chromium, which needs the browser binaries in the image.",
        risk=RISK_MEDIUM,
    ),
    ControlSpec(
        key="SEO_BROWSER_BACKEND",
        label="SEO crawler backend",
        group="integrations",
        kind=KIND_CHOICE,
        default="",
        help="Which browser the SEO crawler uses for pages that need JavaScript.",
        options=(
            ControlOption("", "Auto-detect", "Local Playwright when installed, else Browserbase."),
            ControlOption("local", "Local Playwright", "Local Chromium."),
            ControlOption("browserbase", "Browserbase", "Remote browser. Needs BROWSERBASE_API_KEY."),
        ),
        live=True,
    ),
    _toggle(
        "FREELLM_API_MODEL_CATALOG_ENABLED",
        "Publish model catalogue",
        "integrations",
        "true",
        "Mirror the model catalogue to the DB and serve GET /api/catalog/models. "
        "Advisory only — it never changes brain routing.",
        live=True,
    ),
    _toggle(
        "FREELLM_CATALOG_INCLUDE_ROUTER",
        "Include router providers in the catalogue",
        "integrations",
        "false",
        "Widen the published catalogue to cover LLM-router providers. That "
        "document is a contract other services read, so widening it is deliberate.",
        live=True,
    ),
)

_OBSERVABILITY: tuple[ControlSpec, ...] = (
    _toggle(
        "OTEL_ENABLED",
        "OpenTelemetry tracing",
        "observability",
        "false",
        "Emit OTel spans for requests and agent steps.",
    ),
    _toggle(
        "PROXY_DEFAULT_SYSTEM_PROMPT_ENABLED",
        "Inject default system prompt",
        "observability",
        "true",
        "Prepend the platform system prompt to proxy chat requests that omit one.",
    ),
    _toggle(
        "PROXY_INJECT_STREAM_USAGE",
        "Inject usage into streams",
        "observability",
        "true",
        "Append a usage chunk to streamed responses so clients can account for tokens.",
    ),
    _toggle(
        "PROXY_STRIP_THINK_TAGS",
        "Strip <think> tags",
        "observability",
        "false",
        "Remove reasoning blocks from proxy responses before they reach the client.",
    ),
    ControlSpec(
        key="COST_ATTRIBUTION_LABEL",
        label="Cost attribution label",
        group="observability",
        kind=KIND_TEXT,
        default="",
        help=(
            "Project / billing-group label stamped on every cost record whose caller "
            "passes none; filter with GET /api/metrics/cost-attribution?label=<label>. "
            "One label (only the first comma entry is used). Empty records no label."
        ),
        live=True,
    ),
)

_GATEWAY: tuple[ControlSpec, ...] = (
    _number(
        "GATEWAY_MAX_REQUEST_BYTES",
        "Max request body (bytes)",
        "gateway",
        "0",
        "Reject request bodies larger than this with 413. 0 disables the limit.",
        live=True,
    ),
    _toggle(
        "GATEWAY_SECURITY_HEADERS_ENABLED",
        "Security response headers",
        "gateway",
        "true",
        "Add nosniff, X-Frame-Options: DENY and Cache-Control: no-store to /v1, "
        "/api and /agent responses that do not already set them.",
        live=True,
    ),
    _number(
        "GATEWAY_TOKENS_PER_MINUTE",
        "Token quota per minute",
        "gateway",
        "0",
        "Per-consumer tokens per minute before requests are refused with 429. 0 disables.",
        live=True,
    ),
    _number(
        "GATEWAY_TOKENS_PER_DAY",
        "Token quota per day",
        "gateway",
        "0",
        "Per-consumer tokens per UTC day before requests are refused with 429. 0 disables.",
        live=True,
    ),
    _toggle(
        "GATEWAY_PROMPT_POLICY_ENABLED",
        "Prompt policy",
        "gateway",
        "false",
        "Enforce the deny/allow patterns and system decorators in the file named "
        "by GATEWAY_PROMPT_POLICY_FILE (an env-only path).",
        live=True,
        risk=RISK_MEDIUM,
    ),
    ControlSpec(
        key="GATEWAY_SANITIZER_MODE",
        label="Outbound prompt sanitiser",
        group="gateway",
        kind=KIND_CHOICE,
        default="off",
        help="Redact sensitive values from prompts before they reach an upstream provider.",
        options=(
            ControlOption("off", "Off", "Prompts are forwarded untouched."),
            ControlOption("pii", "PII", "Redact social-security and payment-card numbers."),
            ControlOption(
                "secrets_and_pii",
                "Secrets and PII",
                "Also redact API tokens, bearer headers, connection-URI credentials and key=value secrets.",
            ),
        ),
        live=True,
        risk=RISK_MEDIUM,
    ),
    _toggle(
        "GATEWAY_USAGE_METRICS_ENABLED",
        "Gateway usage metrics",
        "gateway",
        "false",
        "Record per-request tokens, latency, cost and outcome and serve them at GET /gateway/metrics.",
        live=True,
    ),
    _number(
        "GATEWAY_UPSTREAM_RETRIES",
        "Upstream retries",
        "gateway",
        "0",
        "Extra attempts for a non-streaming upstream call after a 429/502/503/504 "
        "or connect error, before falling back to another model. 0 disables.",
        live=True,
        maximum=10,
    ),
    _toggle(
        "GATEWAY_PROXY_CACHE_ENABLED",
        "Proxy response cache",
        "gateway",
        "false",
        "Serve repeated identical non-streaming, temperature-0 chat requests from "
        "memory, per consumer (X-Cache: HIT/MISS).",
        live=True,
    ),
)


CONTROLS: tuple[ControlSpec, ...] = (
    _AGENT_RUNTIME
    + _BRAIN_ROUTING
    + _AUTONOMY
    + _AGENT_LOOP
    + _GOVERNANCE
    + _PLATFORM_OPS
    + _INTEGRATIONS
    + _OBSERVABILITY
    + _GATEWAY
)
