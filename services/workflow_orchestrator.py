"""
services/workflow_orchestrator.py — Canonical Execution Backbone

THE single entry point for ALL agent-driven work in Agency Core.

Golden path (enforced; no bypass):
  CLASSIFY → PLAN → SELECT_SPECIALIST → PREFLIGHT → BIND_CONTEXT →
  EXECUTE → VERIFY → JUDGE → SUMMARIZE → PERSIST → MONITOR

Key design rules:
  - Every transition carries typed Pydantic payloads (extra="forbid").
  - ApprovalGate is mandatory between PLAN and EXECUTE — no code path
    can skip it without explicit approval.
  - SkillBindings are resolved at BIND_CONTEXT and injected into the
    execution context.
  - All other execution paths (AgentRunner.loop, Agency.run_cycle,
    MultiAgentSwarm.run, AgentSwarm.run_phase) are soft-deprecated
    and emit warnings when used outside this orchestrator.
  - #522: Per-phase timeouts (120s default), exponential backoff retries,
    provider failover with llm_provenance tracking.
  - #522: Heartbeat updated after each phase; stall watchdog recovers.
  - #522: Step-level checkpointing persists run state to durable store.
  - #522: Async approve enqueues via FIFO concurrency-limited queue.

Feature flag:
  AGENCY_WORKFLOW_MODE=orchestrator   → enforce golden path (default)
  AGENCY_WORKFLOW_MODE=legacy         → allow old parallel paths (warn)

Usage:
    orchestrator = get_workflow_orchestrator()
    result = await orchestrator.execute(
        request="Fix the failing auth tests",
        user_id="user@example.com",
        company_id="comp_abc",
    )
    # Blocks at ApprovalGate unless auto_approve=True
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field

from packages.runs.orchestrator_binding import mirror_run
from services import workflow_run_guards as guards

log = logging.getLogger("agency.orchestrator")

# ── Timeouts & Retries (#522) ─────────────────────────────────────────────────
_PHASE_TIMEOUT_SEC = float(os.environ.get("ORCHESTRATOR_PHASE_TIMEOUT_SEC", "120"))
_MAX_PHASE_RETRIES = int(os.environ.get("ORCHESTRATOR_MAX_PHASE_RETRIES", "2"))
_BACKOFF_BASE_SEC = float(os.environ.get("ORCHESTRATOR_BACKOFF_BASE_SEC", "1.0"))


async def _probe_operator_brain() -> None:
    """Refresh the cached liveness of the operator's self-hosted brain (never raises)."""
    try:
        from services.operator_brain_live import live_operator_brain
        await live_operator_brain()
    except Exception:
        log.debug("operator brain probe failed", exc_info=True)


def _phase_timeout() -> float | None:
    """The per-phase timeout, or ``None`` while the operator's self-hosted brain serves.

    A home-PC model takes 50-110 s per call, so a 120 s phase cap cut off multi-call
    phases; its calls stay bounded by the brain request timeout and the task timeout.
    """
    from services.operator_brain_live import local_brain_serving
    return None if local_brain_serving() else _PHASE_TIMEOUT_SEC


def _resolve_push_token(github_token: str | None, user_id: str | None) -> str | None:
    """GitHub token used to push branches / open PRs during EXECUTION (#506).

    Precedence:
      1. The per-request / per-user token (Settings > GitHub) always wins.
      2. The operator/server token (GH_TOKEN/GH_PAT/GITHUB_TOKEN) is the fallback
         for internal system runs (no user_id) — and for user-initiated runs only
         when explicitly opted in via ``ORCHESTRATOR_ALLOW_SERVER_TOKEN_FOR_USER_RUNS``.

    Defaulting the opt-in OFF preserves the multi-tenant guard (a user run must not
    silently borrow the service account's repo access); the operator of a
    single-tenant agency sets the flag (or connects a per-user token) so that
    runs can actually open PRs instead of executing and then failing to push.
    """
    if github_token:
        return github_token
    allow_user_runs = os.environ.get(
        "ORCHESTRATOR_ALLOW_SERVER_TOKEN_FOR_USER_RUNS", ""
    ).strip().lower() in ("1", "true", "yes", "on")
    if user_id is None or allow_user_runs:
        return (
            os.environ.get("GH_TOKEN")
            or os.environ.get("GH_PAT")
            or os.environ.get("GITHUB_TOKEN")
        )
    return None


# ── Feature flag ──────────────────────────────────────────────────────────────

WORKFLOW_MODE = os.environ.get("AGENCY_WORKFLOW_MODE", "orchestrator")

if WORKFLOW_MODE not in ("orchestrator", "legacy"):
    log.warning(
        "AGENCY_WORKFLOW_MODE=%r unrecognised; falling back to 'orchestrator'",
        WORKFLOW_MODE,
    )
    WORKFLOW_MODE = "orchestrator"


# ── Orchestrator bypass flag (prevents circular deprecation block) ──────────
# Uses contextvars.ContextVar for async/coroutine safety — each async task
# gets its own isolated bypass flag. When the WorkflowOrchestrator itself
# calls AgentRunner (in _handle_execute), it sets this True to bypass the
# deprecation check. All other callers are blocked.
_BYPASS: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_orchestrator_bypass", default=False
)


async def _resolve_brain_provider(
    exclude_base_urls: set[str] | None = None,
) -> tuple[str, dict | None, str | None]:
    """Resolve the LLM endpoint for agent execution (module-level, #522 failover).

    Resolution order:
      1. AGENT_LLM_BASE_URL env override (with optional AGENT_LLM_API_KEY /
         AGENT_LLM_MODEL) — wins over everything.
      2. Highest-priority configured provider record (the same store the
         Providers screen manages), skipping any whose normalised base URL is in
         *exclude_base_urls* and any non-Ollama provider without an API key.
      3. Local Ollama fallback.

    Returns ``(openai_compatible_base_url, auth_headers_or_None, model_or_None)``.
    Accepting *exclude_base_urls* lets a phase fail over to the NEXT provider in
    priority order after the current one errors.
    """
    exclude = {u.rstrip("/") for u in (exclude_base_urls or set())}

    # 1. Explicit env override — highest precedence.
    env_base = os.environ.get("AGENT_LLM_BASE_URL", "").strip()
    if env_base:
        env_key = os.environ.get("AGENT_LLM_API_KEY", "").strip()
        env_model = os.environ.get("AGENT_LLM_MODEL", "").strip() or None
        headers = {"Authorization": f"Bearer {env_key}"} if env_key else None
        return env_base.rstrip("/"), headers, env_model

    # 2. Configured provider records, ordered by priority (highest first).
    try:
        from backend.server import _list_configured_provider_records
        records = list(await _list_configured_provider_records())
        # Sort by priority (highest first). Records from the store are normally
        # pre-sorted, but resolve defensively so callers passing raw lists (and
        # the failover unit tests) get deterministic highest-priority selection.
        def _prio(rec: dict) -> int:
            try:
                return int(rec.get("priority") or 0)
            except (TypeError, ValueError):
                return 0
        records.sort(key=_prio, reverse=True)
        for rec in records:
            base = str(rec.get("base_url") or "").strip().rstrip("/")
            if not base:
                continue
            rtype = str(rec.get("type") or "").lower()
            key = str(rec.get("api_key") or "").strip()
            if rtype != "ollama" and not key:
                continue
            # Paid (Anthropic) providers are skipped unless the operator has
            # explicitly opted in — checked via backend.server._get_provider_policy()
            # (which reads the DB policy OR the ALLOW_PAID_BRAIN env override).
            if rtype in ("anthropic", "emergent-anthropic"):
                _paid_allowed = False
                try:
                    from backend.server import _get_provider_policy
                    _policy = await _get_provider_policy()
                    _paid_allowed = bool(_policy.get("allow_paid", False))
                except Exception:
                    from packages.ai.brain import allow_paid_brain
                    _paid_allowed = allow_paid_brain()
                if not _paid_allowed:
                    log.debug(
                        "Brain resolver: skipping paid provider %r (allow_paid=False)",
                        rec.get("provider_id"),
                    )
                    continue
            # Native Anthropic appends /v1/messages itself; normalise others to /v1.
            if rtype != "anthropic" and not base.endswith("/v1"):
                base = f"{base}/v1"
            if base.rstrip("/") in exclude:
                continue
            if rtype == "anthropic":
                headers = {"x-api-key": key, "anthropic-version": "2023-06-01"} if key else None
            else:
                headers = {"Authorization": f"Bearer {key}"} if key else None
            model = str(rec.get("default_model") or "").strip() or None
            log.info(
                "Brain provider resolved from provider setup: %s base=%s model=%s",
                rec.get("provider_id"), base, model,
            )
            return base, headers, model
    except Exception:
        log.exception("Brain provider resolution failed — falling back to local Ollama")

    # 3. Local Ollama fallback.
    return (
        os.environ.get("OLLAMA_BASE", "http://localhost:11434").rstrip("/"),
        None,
        None,
    )


# Surfaces that are not a Brain card role but run the agent loop. The internal
# agent passes the resolved model as the loop's requested model, so it must be
# the operator's pick; its first call is the plan, hence the planner's model.
_SURFACE_ROLE = {"internal_agent": "planner"}
_PAID_TYPES = ("anthropic", "emergent-anthropic")


def _endpoint_for_saved_provider(
    records: list[dict], provider: str, model: str, *, allow_paid: bool = False,
) -> tuple[str, dict[str, str] | None, str] | None:
    """The saved Brain provider's record, serving *model*; None when it has none.

    Record ids are slugs (``nvidia-nim``) where BrainConfig names the provider
    (``nvidia``), so a record matches on its id, its ``<provider>-`` prefix or
    its type. A paid record is skipped unless *allow_paid*.
    """
    provider = str(provider or "").strip().lower()
    if not provider:
        return None
    for rec in records:
        rec_id = str(rec.get("provider_id") or "").strip().lower()
        rec_type = str(rec.get("type") or "").strip().lower()
        if not (rec_id == provider or rec_id.startswith(f"{provider}-") or rec_type == provider):
            continue
        if rec_type in _PAID_TYPES and not allow_paid:
            continue
        rec_base = str(rec.get("base_url") or "").strip().rstrip("/")
        rec_key = str(rec.get("api_key") or "").strip()
        if not rec_base or (rec_type != "ollama" and not rec_key):
            continue
        if not rec_base.endswith("/v1") and rec_type != "anthropic":
            rec_base = f"{rec_base}/v1"
        if not rec_key:
            headers = None
        elif rec_type == "anthropic":
            headers = {"x-api-key": rec_key, "anthropic-version": "2023-06-01"}
        else:
            headers = {"Authorization": f"Bearer {rec_key}"}
        return rec_base, headers, model
    return None


async def _saved_provider_endpoint(
    records: list[dict], role: str, cached_model: str,
) -> tuple[str, dict[str, str] | None, str] | None:
    """*role*'s saved model on the saved primary provider, read from one config.

    The cached role model can predate a save the awaited read sees, so an
    operator-saved config supplies both halves of the pair.
    """
    from backend.server import _get_provider_policy
    from packages.ai.brain_config import get_brain_config

    saved = await get_brain_config()
    model = cached_model
    if str(getattr(saved, "updated_at", "") or "").strip():
        model = str(getattr(saved, f"{role}_model", "") or "").strip() or cached_model
    try:
        allow_paid = bool((await _get_provider_policy()).get("allow_paid", False))
    except Exception:
        allow_paid = False
    return _endpoint_for_saved_provider(records, saved.primary_provider, model,
                                        allow_paid=allow_paid)


async def resolve_provider_for(
    surface: str,
) -> tuple[str, dict | None, str | None]:
    """Resolve the LLM endpoint for a named surface (task/chat/ceo/sdlc/…).

    Honours the per-surface assignment in the provider policy, but the paid
    kill-switch always wins: when ``allow_paid`` is False, paid (Anthropic)
    providers are skipped even if the surface explicitly assigns one — this is
    the cost-critical contract that prevents silent credit burn. Falls back to
    the highest-priority free provider, then local Ollama.

    **Brain-policy first**: when a free NVIDIA NIM brain is configured
    (NVIDIA_API_KEY is set), it wins over every DB provider record — this
    prevents a stale/bad-credential MiniMax/DeepSeek record from intercepting
    every agent task with a 401.

    Returns ``(openai_compatible_base_url, auth_headers_or_None, model_or_None)``.
    """
    # Local-first is the live, shared routing policy. The role model stored in
    # BrainConfig may name a cloud provider; it must not jump ahead of a live
    # operator-owned endpoint (including the Qwen4 home-PC tunnel). If that
    # endpoint is offline, continue into the saved role and its cloud fallback.
    try:
        from packages.config.inference_settings import LOCAL_FIRST_FREE_CLOUD, privacy_mode
        if privacy_mode() == LOCAL_FIRST_FREE_CLOUD:
            from services.operator_brain_live import live_operator_endpoint
            local = await live_operator_endpoint()
            if local is not None:
                log.debug("resolve_provider_for(%s): local-first operator brain", surface)
                return local
    except Exception:
        log.debug("resolve_provider_for(%s): local-first brain check failed", surface, exc_info=True)

    # ── DB BrainConfig first (user's UI override takes precedence) ──
    # The admin UI lets the operator set per-role models (planner/executor/
    # verifier/judge) via the BrainConfig card. This should take precedence
    # over env-var-based brain_policy resolution.
    from backend.server import (
        _get_provider_policy,
        _list_configured_provider_records,
    )
    try:
        from packages.ai.brain_config import resolve_role_model_sync
        role = _SURFACE_ROLE.get(surface, surface)
        db_model = resolve_role_model_sync(role, None)
        from packages.ai.brain_config import _ROLE_TO_DB_FIELD, get_brain_config
        if role in _ROLE_TO_DB_FIELD:
            # resolve_role_model_sync reads the cache without awaiting, so a cold
            # cache answers with the env/safe default — which can match a record's
            # default_model in the loop below and return before the saved config is
            # ever read. Await the store first so the model matched is the one the
            # operator saved (2026-12-21).
            saved_cfg = await get_brain_config()
            if str(getattr(saved_cfg, "updated_at", "") or "").strip():
                saved_model = str(
                    getattr(saved_cfg, _ROLE_TO_DB_FIELD[role], "") or ""
                ).strip()
                if saved_model:
                    db_model = saved_model
        if db_model and db_model != "meta/llama-3.3-70b-instruct":
            # DB config returned a non-default model — find the matching provider
            records = list(await _list_configured_provider_records())
            for rec in records:
                rec_model = str(rec.get("default_model") or "").strip()
                rec_base = str(rec.get("base_url") or "").strip().rstrip("/")
                rec_key = str(rec.get("api_key") or "").strip()
                rec_type = str(rec.get("type") or "").lower()
                if not rec_base or (rec_type != "ollama" and not rec_key):
                    continue
                # Match by model name or provider type
                if rec_model == db_model or (rec_model and db_model and rec_model.split("/")[-1] == db_model.split("/")[-1]):
                    if not rec_base.endswith("/v1") and rec_type != "anthropic":
                        rec_base = f"{rec_base}/v1"
                    # Native Anthropic authenticates with x-api-key, not Bearer; the
                    # saved record's key otherwise 401s on {base}/v1/messages.
                    if not rec_key:
                        headers = None
                    elif rec_type == "anthropic":
                        headers = {"x-api-key": rec_key, "anthropic-version": "2023-06-01"}
                    else:
                        headers = {"Authorization": f"Bearer {rec_key}"}
                    log.debug("resolve_provider_for(%s): using DB BrainConfig model=%s via %s", surface, db_model, rec.get("provider_id"))
                    return rec_base, headers, db_model
            # No record defaults to that model: serve it from the saved provider's
            # record. Without this a Brain-card pick the record doesn't default to
            # (qwen/qwen4-35b-a3b on NVIDIA, whose env default is nemotron-3-ultra)
            # was ignored and every task ran on the env default (2026-12-20).
            # Only for a Brain card role: any other surface's model is the safe
            # default, which the operator never paired with the saved provider.
            picked = None
            if role in _ROLE_TO_DB_FIELD:
                picked = await _saved_provider_endpoint(records, role, db_model)
            if picked is not None:
                log.debug("resolve_provider_for(%s): using DB BrainConfig model=%s",
                          surface, picked[2])
                return picked
            # Model not found in provider records — try brain_policy as fallback
    except Exception:
        pass

    # ── The operator's self-hosted brain (default provider record), while it answers ──
    # Without this, any surface not named in the BrainConfig roles (e.g. the internal
    # agent's coding loop) ran on NVIDIA whenever NVIDIA_API_KEY was set, and the home
    # PC the operator chose sat idle. When the PC is off this returns None.
    try:
        from services.operator_brain_live import live_operator_endpoint
        local = await live_operator_endpoint()
        if local is not None:
            log.debug("resolve_provider_for(%s): using the operator's self-hosted brain", surface)
            return local
    except Exception:
        log.debug("resolve_provider_for(%s): operator brain check failed", surface, exc_info=True)

    # ── Brain-policy fallback: free NVIDIA NIM when no DB config ──
    try:
        import packages.ai.brain as brain_policy
        nvidia = brain_policy.resolve_free_nvidia_brain()
        if nvidia is not None:
            base, headers, model = nvidia
            log.debug(
                "resolve_provider_for(%s): using free NVIDIA brain (model=%s)", surface, model,
            )
            return base, headers, model
    except Exception:
        pass

    try:
        policy = await _get_provider_policy()
    except Exception:
        policy = {"allow_paid": False, "surfaces": {}}
    allow_paid = bool(policy.get("allow_paid", False))
    preferred = (policy.get("surfaces") or {}).get(surface)

    records = list(await _list_configured_provider_records())

    def _prio(rec: dict) -> int:
        try:
            return int(rec.get("priority") or 0)
        except (TypeError, ValueError):
            return 0

    records.sort(key=_prio, reverse=True)

    def _is_paid(rec: dict) -> bool:
        return str(rec.get("type") or "").lower() in ("anthropic", "emergent-anthropic")

    def _build(rec: dict) -> tuple[str, dict | None, str | None]:
        base = str(rec.get("base_url") or "").strip().rstrip("/")
        rtype = str(rec.get("type") or "").lower()
        key = str(rec.get("api_key") or "").strip()
        if rtype != "anthropic" and not base.endswith("/v1"):
            base = f"{base}/v1"
        if rtype == "anthropic":
            headers = {"x-api-key": key, "anthropic-version": "2023-06-01"} if key else None
        else:
            headers = {"Authorization": f"Bearer {key}"} if key else None
        model = str(rec.get("default_model") or "").strip() or None
        return base, headers, model

    # Candidate order: the surface's explicit assignment first (unless "auto"),
    # then everything else by descending priority.
    ordered: list[dict] = []
    if preferred and preferred != "auto":
        ordered += [r for r in records if r.get("provider_id") == preferred]
    ordered += [r for r in records if r not in ordered]

    for rec in ordered:
        if not str(rec.get("base_url") or "").strip():
            continue
        rtype = str(rec.get("type") or "").lower()
        if rtype != "ollama" and not str(rec.get("api_key") or "").strip():
            continue
        if _is_paid(rec) and not allow_paid:
            log.debug(
                "resolve_provider_for(%s): skipping paid provider %r (allow_paid=False)",
                surface, rec.get("provider_id"),
            )
            continue
        return _build(rec)

    # Local Ollama fallback.
    return (
        os.environ.get("OLLAMA_BASE", "http://localhost:11434").rstrip("/"),
        None,
        None,
    )


def _orchestrator_bypass() -> bool:
    """True when the WorkflowOrchestrator is the caller (bypass deprecation)."""
    return _BYPASS.get()


def is_legacy_mode() -> bool:
    """True when parallel execution paths are allowed (with warnings)."""
    return WORKFLOW_MODE == "legacy" or _BYPASS.get()


def emit_deprecation(caller: str) -> None:
    """Log a deprecation warning when a parallel path is used."""
    log.warning(
        "DEPRECATED EXECUTION PATH: %s bypasses WorkflowOrchestrator. "
        "Set AGENCY_WORKFLOW_MODE=orchestrator to enforce the golden path. "
        "This path will be removed in a future release.",
        caller,
    )


# ── Utility re-exports ────────────────────────────────────────────────────────
# _merge_changed_files is canonical in services.ceo_dispatcher; re-exported here
# so code that imports it from workflow_orchestrator continues to work (#ci-fix).
from services.ceo_dispatcher import _merge_changed_files  # noqa: E402

# ── Golden Path Phases ────────────────────────────────────────────────────────


class Phase(Enum):
    """The 11 canonical phases of the Agency Core golden path."""

    CLASSIFY = "classify"
    PLAN = "plan"
    SELECT_SPECIALIST = "select_specialist"
    PREFLIGHT = "preflight"
    BIND_CONTEXT = "bind_context"
    EXECUTE = "execute"
    VERIFY = "verify"
    JUDGE = "judge"
    SUMMARIZE = "summarize"
    PERSIST = "persist"
    MONITOR = "monitor"


GOLDEN_PATH: list[Phase] = [
    Phase.CLASSIFY,
    Phase.PLAN,
    Phase.SELECT_SPECIALIST,
    Phase.PREFLIGHT,
    Phase.BIND_CONTEXT,
    Phase.EXECUTE,
    Phase.VERIFY,
    Phase.JUDGE,
    Phase.SUMMARIZE,
    Phase.PERSIST,
    Phase.MONITOR,
]

TERMINAL_PHASES: frozenset[Phase] = frozenset({
    Phase.SUMMARIZE,  # after summarize, persist+monitor are fire-and-forget
})


# ── Typed Contracts ────────────────────────────────────────────────────────────


class ExecutionRequest(BaseModel):
    """Canonical request to execute work through the golden path.

    This is the ONLY entry point for agent-driven work.  All other paths
    (AgentRunner.run, Agency.run_cycle, etc.) are soft-deprecated.
    """

    model_config = ConfigDict(extra="forbid")

    request: str = Field(..., min_length=1, max_length=16000)
    user_id: str | None = None
    company_id: str | None = None
    session_id: str | None = None
    auto_approve: bool = Field(
        default=False,
        description="Skip ApprovalGate for trusted/internal callers",
    )
    max_steps: int = Field(default=30, ge=1, le=100)
    metadata: dict[str, Any] = Field(default_factory=dict)
    # The CALLER's GitHub token, so workflow execution acts with the user's own
    # repo permissions — not the server-wide service account. exclude=True keeps
    # it out of every model_dump()/as_dict() so it never leaks in API output.
    github_token: str | None = Field(default=None, exclude=True, repr=False)
    worktree_path: str | None = Field(
        default=None,
        description="Optional worktree isolation path for git worktree-based execution (#504).",
    )


class ClassifyOutput(BaseModel):
    """CLASSIFY phase: domain and task type determination."""

    model_config = ConfigDict(extra="forbid")

    domain: str = Field(default="general")
    task_type: str = Field(default="general")
    complexity: str = Field(default="medium")
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)


class PlanOutput(BaseModel):
    """PLAN phase: structured execution plan."""

    model_config = ConfigDict(extra="forbid")

    goal: str
    steps: list[dict[str, Any]] = Field(default_factory=list)
    estimated_files: list[str] = Field(default_factory=list)
    requires_risky_review: bool = False
    requires_approval: bool = True


class SpecialistSelection(BaseModel):
    """SELECT_SPECIALIST phase: which specialist(s) handle this work."""

    model_config = ConfigDict(extra="forbid")

    specialist_ids: list[str] = Field(default_factory=list)
    specialist_names: list[str] = Field(default_factory=list)
    families: list[str] = Field(default_factory=list)
    routing_reason: str = ""


class PreflightReport(BaseModel):
    """PREFLIGHT phase: readiness check before execution."""

    model_config = ConfigDict(extra="forbid")

    ready: bool = False
    issues: list[dict[str, str]] = Field(default_factory=list)
    warnings: list[dict[str, str]] = Field(default_factory=list)
    provider_health: dict[str, bool] = Field(default_factory=dict)
    git_ready: bool = False
    workspace_ok: bool = False


class BoundContext(BaseModel):
    """BIND_CONTEXT phase: resolved skills, memory, and company graph."""

    model_config = ConfigDict(extra="forbid")

    skill_ids: list[str] = Field(default_factory=list)
    memory_keys: list[str] = Field(default_factory=list)
    company_graph_snapshot: dict[str, Any] = Field(default_factory=dict)
    workspace_path: str | None = None


class ExecutionResult(BaseModel):
    """EXECUTE phase: raw result from specialist agent(s)."""

    model_config = ConfigDict(extra="forbid")

    output: str = ""
    changed_files: list[str] = Field(default_factory=list)
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    duration_ms: int = 0


class VerificationResult(BaseModel):
    """VERIFY phase: post-execution verification."""

    model_config = ConfigDict(extra="forbid")

    passed: bool = False
    checks: list[dict[str, Any]] = Field(default_factory=list)
    test_results: dict[str, Any] = Field(default_factory=dict)
    pr_verified: bool = False
    issues: list[str] = Field(default_factory=list)


class JudgeVerdict(BaseModel):
    """JUDGE phase: final pass/fail verdict."""

    model_config = ConfigDict(extra="forbid")

    verdict: str = Field(default="BLOCKED")  # APPROVED | APPROVED_WITH_CONDITIONS | REJECTED | BLOCKED
    security: str = Field(default="PASS")    # PASS | WARN | FAIL
    correctness: str = Field(default="PASS")  # PASS | WARN | FAIL
    notes: str = ""


class SummaryOutput(BaseModel):
    """SUMMARIZE phase: human-readable summary."""

    model_config = ConfigDict(extra="forbid")

    summary: str = ""
    next_steps: list[str] = Field(default_factory=list)
    evidence: list[dict[str, Any]] = Field(default_factory=list)


class PersistOutput(BaseModel):
    """PERSIST phase: what was written to Company Graph and durable storage."""

    model_config = ConfigDict(extra="forbid")

    company_graph_updated: bool = False
    session_events_written: int = 0
    artifact_paths: list[str] = Field(default_factory=list)


class MonitorOutput(BaseModel):
    """MONITOR phase: KPIs logged for autonomous operation tracking."""

    model_config = ConfigDict(extra="forbid")

    time_to_pickup_ms: int = 0
    time_to_first_heartbeat_ms: int = 0
    time_to_resolution_ms: int = 0
    specialist_utilization: dict[str, int] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)



# ── CEO Dispatcher integration ────────────────────────────────────────────────
# Observability counters for the CEO-routing fallback path.

_ceo_fallback_stats: dict[str, int] = {
    "verdict_non_ok": 0,
    "transport_error": 0,
    "ceo_ok": 0,
    "ceo_low_complexity_bypass": 0,
}


def _record_ceo_fallback(reason: str) -> None:
    """Increment the named counter (silently ignores unknown reasons)."""
    if reason in _ceo_fallback_stats:
        _ceo_fallback_stats[reason] += 1


def get_ceo_fallback_stats() -> dict[str, int]:
    """Return a snapshot of the CEO fallback counters."""
    return dict(_ceo_fallback_stats)


def reset_ceo_fallback_stats() -> None:
    """Zero all CEO fallback counters (useful for testing)."""
    for k in _ceo_fallback_stats:
        _ceo_fallback_stats[k] = 0


def _get_ceo_dispatcher():
    """Return the shared CEODispatcher singleton (importable for monkeypatching)."""
    from services.ceo_dispatcher import get_ceo_dispatcher
    return get_ceo_dispatcher()

# ── Orchestrator ──────────────────────────────────────────────────────────────


@dataclass
class WorkflowRun:
    """In-flight state for a single golden-path execution."""

    run_id: str = field(default_factory=lambda: "wfo_" + secrets.token_hex(6))
    started_at: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    status: str = "pending"  # pending → running → awaiting_approval → executing → queued → done | failed | cancelled

    # Multi-tenant ownership — set from the originating ExecutionRequest so
    # list_runs/get_run/approve can be scoped per user (admin sees all).
    user_id: str | None = None
    company_id: str | None = None

    # ── #522: Reliability fields ─────────────────────────────────────────
    # Heartbeat updated after every phase; watchdog detects stalls.
    last_heartbeat: float = field(default_factory=time.time)
    # Retry counter for auto-requeue on stall.
    retry_count: int = 0
    # LLM provenance per phase: {"classify": "nvidia-nim/nemotron-super", ...}
    llm_provenance: dict[str, str] = field(default_factory=dict)
    # Phase attempt counters for retry tracking.
    phase_attempts: dict[str, int] = field(default_factory=dict)

    # Phase outputs (None until the phase completes)
    classify: ClassifyOutput | None = None
    plan: PlanOutput | None = None
    specialist: SpecialistSelection | None = None
    preflight: PreflightReport | None = None
    bound_context: BoundContext | None = None
    execution: ExecutionResult | None = None
    verification: VerificationResult | None = None
    judge: JudgeVerdict | None = None
    summary: SummaryOutput | None = None
    persist: PersistOutput | None = None
    monitor: MonitorOutput | None = None

    approved: bool = False
    approved_by: str | None = None
    approved_at: str | None = None
    current_phase: str | None = None
    error: str | None = None
    # G5: the merge/land decision resolved from the company's DeliveryPolicy.
    merge_decision: dict[str, Any] | None = None
    # Store the original request for resume-after-approval
    _request: Any = None

    def as_dict(self) -> dict[str, Any]:
        def _dump(val):
            """Safely serialize phase output — handles both Pydantic models and raw dicts."""
            if val is None:
                return None
            if hasattr(val, 'model_dump'):
                return val.model_dump()
            if isinstance(val, dict):
                return val
            return str(val)

        return {
            "run_id": self.run_id,
            "started_at": self.started_at,
            "status": self.status,
            "current_phase": self.current_phase,
            "user_id": self.user_id,
            "company_id": self.company_id,
            "approved": self.approved,
            "approved_by": self.approved_by,
            "approved_at": self.approved_at,
            "last_heartbeat": self.last_heartbeat,
            "retry_count": self.retry_count,
            "llm_provenance": self.llm_provenance,
            "classify": _dump(self.classify),
            "plan": _dump(self.plan),
            "specialist": _dump(self.specialist),
            "preflight": _dump(self.preflight),
            "bound_context": _dump(self.bound_context),
            "execution": _dump(self.execution),
            "verification": _dump(self.verification),
            "judge": _dump(self.judge),
            "summary": _dump(self.summary),
            "persist": _dump(self.persist),
            "monitor": _dump(self.monitor),
            "error": self.error,
            "_request": self._request.model_dump() if self._request and hasattr(self._request, 'model_dump') else None,
        }


@dataclass
class MergeDecision:
    """G5: how a completed run should land, derived from the company's
    DeliveryPolicy.

    action is one of:
      * ``telegram_gate``            — first merge for this repo; pause for human
        consent before any push (``requires_approval=True``).
      * ``open_pr``                  — consented + protected: open a PR.
      * ``direct_push``              — consented + direct-push policy: push to the
        default branch.
      * ``awaiting_repo_connection`` — the company has no repo wired up yet.
    """

    action: str
    requires_approval: bool = False
    reason: str = ""


class WorkflowOrchestrator:
    """Canonical execution backbone for Agency Core.

    All agent-driven work MUST flow through ``execute()``.  Parallel paths
    (AgentRunner.run, Agency.run_cycle, etc.) are soft-deprecated.

    The orchestrator enforces the golden path:
      CLASSIFY → PLAN → SELECT_SPECIALIST → PREFLIGHT → BIND_CONTEXT →
      EXECUTE → VERIFY → JUDGE → SUMMARIZE → PERSIST → MONITOR

    ApprovalGate: after PLAN, execution blocks until ``approve()`` is called
    (unless ``auto_approve=True`` in the ExecutionRequest).
    """

    def __init__(self) -> None:
        self._runs: dict[str, WorkflowRun] = {}
        self._phase_handlers: dict[Phase, Callable] = {}
        self._register_default_handlers()
        # #522: Checkpoint store for crash recovery (lazy init)
        self._checkpoint_store = None

    def _get_checkpoint_store(self):
        if self._checkpoint_store is None:
            try:
                from services.orchestrator_checkpoint import get_orchestrator_checkpoint_store
                self._checkpoint_store = get_orchestrator_checkpoint_store()
            except Exception:
                self._checkpoint_store = _NoopStore()
        return self._checkpoint_store

    async def _checkpoint(self, run: WorkflowRun) -> None:
        """Persist run state for crash recovery, and mirror it into the run ledger."""
        try:
            await self._get_checkpoint_store().save(run)
        except Exception as exc:
            log.debug("Checkpoint save failed for run %s (non-fatal): %s", run.run_id, exc)
        await mirror_run(run)

    # ── Public API ────────────────────────────────────────────────────────────

    async def _run_phase_with_timeout(
        self, run: WorkflowRun, req: ExecutionRequest, phase: Phase, handler: Callable
    ) -> None:
        """Run a phase with timeout, retries, and provider provenance tracking (#522).

        Each LLM-bearing phase is wrapped in asyncio.wait_for() with
        _PHASE_TIMEOUT_SEC (default 120s).  On timeout, the phase is retried
        up to _MAX_PHASE_RETRIES times with exponential backoff.  Provider
        provenance is recorded in run.llm_provenance[phase.value].
        """
        attempt = 0
        last_exc: Exception | None = None

        while attempt <= _MAX_PHASE_RETRIES:
            run.phase_attempts[phase.value] = attempt + 1
            try:
                started = time.time()
                # Periodic heartbeat — update last_heartbeat every 30s while the
                # phase runs so the supervisor knows it is not stalled (#522).
                async def _heartbeat():
                    while True:
                        await asyncio.sleep(30)
                        run.last_heartbeat = time.time()
                heartbeat_task = asyncio.create_task(_heartbeat())
                try:
                    await asyncio.wait_for(handler(run, req), timeout=_phase_timeout())
                finally:
                    heartbeat_task.cancel()
                    try:
                        await heartbeat_task
                    except asyncio.CancelledError:
                        pass
                elapsed = time.time() - started
                run.last_heartbeat = time.time()
                log.debug(
                    "Phase %s completed in %.1fs (attempt %d)",
                    phase.value, elapsed, attempt + 1,
                )
                return
            except asyncio.TimeoutError:
                attempt += 1
                last_exc = TimeoutError(f"Phase {phase.value} timed out after {_PHASE_TIMEOUT_SEC}s")
                log.warning(
                    "Phase %s timed out (attempt %d/%d)",
                    phase.value, attempt, _MAX_PHASE_RETRIES + 1,
                )
                if attempt <= _MAX_PHASE_RETRIES:
                    backoff = _BACKOFF_BASE_SEC * (2 ** (attempt - 1))
                    await asyncio.sleep(backoff)
            except Exception as exc:
                attempt += 1
                last_exc = exc
                log.warning(
                    "Phase %s failed (attempt %d/%d): %s",
                    phase.value, attempt, _MAX_PHASE_RETRIES + 1, exc,
                )
                if attempt <= _MAX_PHASE_RETRIES and self._is_retryable(exc):
                    backoff = _BACKOFF_BASE_SEC * (2 ** (attempt - 1))
                    await asyncio.sleep(backoff)
                elif not self._is_retryable(exc):
                    break

        raise last_exc or RuntimeError(f"Phase {phase.value} failed after {attempt} attempts")

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        """True when this error class is worth retrying (transient)."""
        name = type(exc).__name__
        if name in ("UserTokenQuotaExceeded", "AgentBudgetExceeded"):
            return False  # a spent daily allowance cannot recover by retrying
        msg = str(exc).lower()
        retryable = {
            "TimeoutError", "ConnectionError", "ConnectionRefusedError",
            "ConnectionResetError", "RemoteDisconnected", "ReadTimeout",
            "ConnectTimeout", "HTTPError",  # some httpx errors
        }
        if name in retryable:
            return True
        for signal in ("429", "503", "502", "timeout", "connection", "throttl", "rate limit"):
            if signal in msg:
                return True
        return False

    @staticmethod
    def _new_run(req: ExecutionRequest | None, run_id: str | None) -> WorkflowRun:
        """A blank run; it keeps *run_id* when resuming so a recovery never forks a second run."""
        extra = {"run_id": run_id} if run_id else {}
        return WorkflowRun(user_id=req.user_id if req else None,
                           company_id=req.company_id if req else None, **extra)

    async def execute(
        self, req: ExecutionRequest, *, resume_run_id: str | None = None
    ) -> WorkflowRun:
        """Execute a request through the full golden path.

        Blocks at ApprovalGate unless ``req.auto_approve`` is True.
        If ``resume_run_id`` is provided, resumes from that run and skips
        phases that already have output.
        Returns the completed WorkflowRun. With the kill switch on, returns a
        failed run without starting any phase.
        """
        from packages.ai.agent_budget import agent_scope, current_agent
        from packages.ai.user_token_quota import user_quota_refusal_async, user_scope
        from packages.config.autonomy_limits import kill_switch_engaged

        if kill_switch_engaged():
            run = self._runs.get(resume_run_id or "") or self._new_run(req, resume_run_id)
            self._runs[run.run_id] = run
            run.status = "failed"
            run.error = "KillSwitchEngaged: AGENCY_KILL_SWITCH is on"
            log.warning("WorkflowOrchestrator: refused run — kill switch engaged")
            await self._checkpoint(run)  # a refused run must not be revived at the next restart
            return run
        # Per-user daily token cap (AGENT_USER_TOKENS_PER_DAY): refuse before any phase runs.
        refusal = await user_quota_refusal_async(req.user_id)
        if refusal:
            run = self._runs.get(resume_run_id or "") or self._new_run(req, resume_run_id)
            self._runs[run.run_id] = run
            run.status = "failed"
            run.error = f"UserTokenQuotaExceeded: {refusal}"
            await self._checkpoint(run)  # a refused run must not be revived at the next restart
            return run
        await _probe_operator_brain()  # so _phase_timeout() knows whether the home PC serves
        # Keep an agent the caller already bound (e.g. the dispatcher's task agent).
        agent = str(req.metadata.get("agent") or current_agent() or "orchestrator")
        with user_scope(req.user_id), agent_scope(agent):
            return await self._execute_golden_path(req, resume_run_id=resume_run_id)

    async def _execute_golden_path(
        self, req: ExecutionRequest, *, resume_run_id: str | None
    ) -> WorkflowRun:
        run = self._runs.get(resume_run_id or "") or self._new_run(None, resume_run_id)
        attempt = guards.begin_attempt(run)  # an older attempt of this run may no longer publish
        run._request = req
        # Stamp ownership from the originating request (new runs only; resumed
        # runs keep their original owner so approval can't re-attribute them).
        if run.user_id is None:
            run.user_id = req.user_id
        if run.company_id is None:
            run.company_id = req.company_id
        run.status = "running"
        self._runs[run.run_id] = run
        await mirror_run(run)

        log.info("WorkflowOrchestrator: run=%s request=%.100s", run.run_id, req.request)

        # Phase → output mapping for skip detection when resuming
        _PHASE_OUTPUT = {
            Phase.CLASSIFY: "classify",
            Phase.PLAN: "plan",
            Phase.SELECT_SPECIALIST: "specialist",
            Phase.PREFLIGHT: "preflight",
            Phase.BIND_CONTEXT: "bound_context",
            Phase.EXECUTE: "execution",
            Phase.VERIFY: "verification",
            Phase.JUDGE: "judge",
            Phase.SUMMARIZE: "summary",
            Phase.PERSIST: "persist",
            Phase.MONITOR: "monitor",
        }

        for phase in GOLDEN_PATH:
            run.current_phase = phase.value

            # Skip already-completed phases when resuming
            attr_name = _PHASE_OUTPUT.get(phase)
            if attr_name and resume_run_id:
                existing = getattr(run, attr_name, None)
                if existing is not None and phase == Phase.PLAN and not req.auto_approve and not run.approved:
                    return await self._park_unapproved_resume(run)
                if existing is not None:
                    log.debug(
                        "WorkflowOrchestrator: run=%s skipping completed phase %s",
                        run.run_id, phase.value,
                    )
                    continue

            log.debug("WorkflowOrchestrator: run=%s phase=%s", run.run_id, phase.value)

            try:
                handler = self._phase_handlers.get(phase)
                if handler is None:
                    log.warning("No handler registered for phase %s — skipping", phase)
                    continue

                # #522: Run phase with timeout, retries, and heartbeat tracking.
                # LLM-bearing phases (PLAN, EXECUTE, VERIFY, JUDGE) get the full
                # timeout/retry treatment; lightweight phases (CLASSIFY, PERSIST)
                # run directly.
                _LLM_PHASES = {Phase.PLAN, Phase.BIND_CONTEXT, Phase.EXECUTE, Phase.VERIFY, Phase.JUDGE}
                if phase in _LLM_PHASES:
                    await self._run_phase_with_timeout(run, req, phase, handler)
                else:
                    await handler(run, req)
                    run.last_heartbeat = time.time()
                if not guards.is_current(run, attempt):
                    return run  # abandoned or superseded: its outcome is not this attempt's to publish

                # Attribute the rest of the run's LLM spend to the chosen specialist.
                if phase == Phase.SELECT_SPECIALIST and run.specialist and run.specialist.specialist_names:
                    from packages.ai.agent_budget import bind_agent
                    bind_agent(run.specialist.specialist_names[0])

                # #522: Checkpoint after each successful phase.
                await self._checkpoint(run)

                # ApprovalGate after PLAN
                if phase == Phase.PLAN and not req.auto_approve and not run.approved:
                    run.status = "awaiting_approval"
                    await self._checkpoint(run)
                    log.info(
                        "WorkflowOrchestrator: run=%s PAUSED at ApprovalGate — "
                        "call approve() to continue",
                        run.run_id,
                    )
                    await self._notify_approval_gate(run, req)
                    return run

            except Exception as exc:
                log.exception("WorkflowOrchestrator: run=%s phase=%s FAILED", run.run_id, phase)
                if not guards.is_current(run, attempt):
                    return run
                run.status = "failed"
                run.error = f"{type(exc).__name__}: {exc}"
                await self._checkpoint(run)
                return run

        if not guards.is_current(run, attempt):
            return run
        if run.verification is not None and not run.verification.passed:
            run.status = "failed"
            run.error = run.error or "; ".join(
                run.verification.issues or ["Verification failed"]
            )
            log.info(
                "WorkflowOrchestrator: run=%s FAILED — verification did not pass", run.run_id
            )
            # The checkpoint, not only the ledger: a checkpoint left "running" is
            # revived and re-executed by restore_in_flight() on every restart.
            await self._checkpoint(run)
            return run

        run.status = "done"
        log.info("WorkflowOrchestrator: run=%s DONE", run.run_id)
        await self._checkpoint(run)
        return run

    async def _park_unapproved_resume(self, run: WorkflowRun) -> WorkflowRun:
        """A resume reached a finished PLAN that was never approved: park it at the gate again."""
        run.status = "awaiting_approval"
        await self._checkpoint(run)
        log.warning("WorkflowOrchestrator: run=%s resumed without approval; parked at the gate", run.run_id)
        return run

    async def approve_and_resume(
        self, run_id: str, approved_by: str = "human"
    ) -> WorkflowRun:
        """Approve a run paused at the ApprovalGate and resume execution.

        Returns the completed run after all phases finish.
        """
        run = self.approve(run_id, approved_by=approved_by)
        if run._request is not None:
            return await self.execute(run._request, resume_run_id=run_id)
        return run

    async def approve_async(self, run_id: str, approved_by: str = "human") -> WorkflowRun:
        """#522: Approve a run and enqueue it for async execution via the FIFO queue.

        Returns IMMEDIATELY (the caller gets 202) — the run executes asynchronously
        when a concurrency slot opens.  This prevents the approve endpoint from
        blocking (and timing out) on long-running executions.
        """
        from packages.config import runs_settings
        if runs_settings.orchestrator_queue_durable():  # a durable job may resume it after a restart
            run = await guards.approve_and_persist(self._get_checkpoint_store(), run_id,
                                                   lambda: self.approve(run_id, approved_by=approved_by))
        else:
            run = self.approve(run_id, approved_by=approved_by)
        return await self._enqueue_resume(run)

    async def resume_failed(self, run_id: str) -> WorkflowRun:
        """Operator resume of a failed or cancelled run; finished phases are not re-run.

        Raises ``KeyError`` for an unknown run and ``ValueError`` when the run is not
        resumable. Restart recovery never calls this: a failed run is revived only here.
        """
        from services.workflow_resume import resume_refusal

        run = self._runs.get(run_id)
        if run is None:
            raise KeyError(run_id)
        refusal = resume_refusal(run)
        if refusal:
            raise ValueError(refusal)
        previous_error, run.error = run.error, None
        result = await self._enqueue_resume(run)
        if result.status in ("failed", "cancelled") and result.error is None:
            result.error = previous_error  # the queue refused it: keep why it ended
        return result

    async def _enqueue_resume(self, run: WorkflowRun) -> WorkflowRun:
        """Queue *run* to resume from its first unfinished phase (inline if no queue)."""
        run_id = run.run_id
        try:
            from services.orchestrator_queue import get_orchestrator_queue
            from services.orchestrator_supervisor import execute_workflow_job, workflow_execute_job
            queue = get_orchestrator_queue()
            queued = await queue.enqueue(
                run_id,
                execute_workflow_job,
                self.execute,
                run._request,
                resume_run_id=run_id,
                durable_job=workflow_execute_job(run._request),
            )
            if queued is False:  # refused: never report a run as queued that is not
                log.warning("Run %s was not queued (duplicate or run store unavailable); "
                            "the supervisor will retry it", run_id)
                return run
            run.status = "queued"
        except Exception:
            # Fall back to inline execution if queue is unavailable
            log.warning("Orchestrator queue unavailable — falling back to inline execution")
            return await self.execute(run._request, resume_run_id=run_id)
        return run

    async def _requeue_restored(self, run_id: str, run: Any) -> None:
        """Re-queue one restored run, saying so when the queue refuses it."""
        try:
            from services.orchestrator_queue import get_orchestrator_queue
            from services.orchestrator_supervisor import resume_restored_job, workflow_execute_job
            queued = await get_orchestrator_queue().enqueue(
                run_id, resume_restored_job, self, run._request, run_id,
                durable_job=workflow_execute_job(run._request))
            if queued is False:
                log.warning("Restored run %s was not re-queued (duplicate or run store unavailable)",
                            run_id)
        except Exception:
            log.warning("Could not re-queue restored run %s", run_id, exc_info=True)

    @staticmethod
    def _run_from_snapshot(run_id: str, snapshot: dict[str, Any]) -> WorkflowRun:
        """Rebuild a WorkflowRun (typed phase outputs, request) from a checkpoint snapshot."""
        # Reconstruct a minimal run from the snapshot
        run = WorkflowRun(run_id=run_id)
        run.status = snapshot.get("status", "queued")
        run.current_phase = snapshot.get("current_phase")
        run.user_id = snapshot.get("user_id")
        run.company_id = snapshot.get("company_id")
        run.last_heartbeat = snapshot.get("last_heartbeat", time.time())
        run.retry_count = snapshot.get("retry_count", 0)
        run.llm_provenance = snapshot.get("llm_provenance", {})
        run.phase_attempts = snapshot.get("phase_attempts", {})
        run.approved = snapshot.get("approved", False)
        run.error = snapshot.get("error")
        # Restore phase outputs as their TYPED models (not raw dicts) so
        # skip-detection and the post-loop run.verification.passed check
        # work on resume without AttributeError.
        _phase_models = {
            "classify": ClassifyOutput,
            "plan": PlanOutput,
            "specialist": SpecialistSelection,
            "preflight": PreflightReport,
            "bound_context": BoundContext,
            "execution": ExecutionResult,
            "verification": VerificationResult,
            "judge": JudgeVerdict,
            "summary": SummaryOutput,
            "persist": PersistOutput,
            "monitor": MonitorOutput,
        }
        for _attr, _model in _phase_models.items():
            _val = snapshot.get(_attr)
            if _val is None:
                continue
            if isinstance(_val, dict):
                try:
                    setattr(run, _attr, _model(**_val))
                except Exception:
                    setattr(run, _attr, _val)
            else:
                setattr(run, _attr, _val)
        # Restore _request so supervisor can requeue without losing the original task.
        _req_dict = snapshot.get("_request")
        if _req_dict and isinstance(_req_dict, dict):
            try:
                run._request = ExecutionRequest(**_req_dict)
            except Exception:
                pass
        return run

    async def load_checkpointed_run(self, run_id: str, *, refresh: bool = False) -> WorkflowRun | None:
        """The in-memory run for *run_id*, restored from its checkpoint when absent. Never raises.

        A takeover passes ``refresh=True``: another process may have checkpointed more phases
        since this one cached the run, so the stored checkpoint replaces the cached state; when it
        cannot be loaded the answer is ``None`` (fail closed), never the possibly stale cached run.
        A local continuation keeps the cached run, which already holds the current state.
        """
        if run_id in self._runs and not refresh:
            return self._runs[run_id]
        try:
            snapshot = await guards.load_in_flight_snapshot(self._get_checkpoint_store(), run_id)
            if snapshot:
                self._runs[run_id] = run = self._run_from_snapshot(run_id, snapshot)
                return run
        except Exception:
            log.warning("Could not load the checkpoint of run %s", run_id, exc_info=True)
        return None if refresh else self._runs.get(run_id)

    async def restore_in_flight(self) -> int:
        """#522: Restore in-flight runs from checkpoint store after a restart.

        Returns the number of runs restored.
        """
        try:
            docs = await self._get_checkpoint_store().restore_in_flight_runs()
            count = 0
            for doc in docs:
                run_id = doc.get("run_id")
                snapshot = doc.get("snapshot", {})
                if not run_id or not snapshot:
                    continue
                run = self._run_from_snapshot(run_id, snapshot)
                self._runs[run_id] = run
                # A checkpointed run with no persisted request can never be
                # resumed (execute() needs req.user_id/company_id). Mark it
                # failed instead of leaving it queued for the supervisor to
                # crash on execute(None, ...).
                if run._request is None and run.status in ("queued", "running", "pending"):
                    run.status = "failed"
                    run.error = (
                        f"Cannot resume run {run_id}: checkpoint has no persisted request"
                    )
                    await self._checkpoint(run)  # terminal: not restored again next boot
                    count += 1
                    continue
                # Re-enqueue queued/pending runs so they resume execution.
                if run.status in ("queued", "running", "pending") and run._request is not None:
                    await self._requeue_restored(run_id, run)
                count += 1
            log.info("Restored %d in-flight run(s) from checkpoint store", count)
            return count
        except Exception as exc:
            log.warning("Failed to restore in-flight runs: %s", exc)
            return 0

    def approve(self, run_id: str, approved_by: str = "human") -> WorkflowRun:
        """Approve a run paused at the ApprovalGate.

        The caller must re-invoke ``execute()`` with the same ExecutionRequest
        to resume from the phase after PLAN.
        """
        run = self._runs.get(run_id)
        if run is None:
            raise KeyError(f"WorkflowRun {run_id!r} not found")
        if run.status != "awaiting_approval":
            raise ValueError(
                f"Run {run_id} is {run.status!r}, not awaiting_approval"
            )
        run.approved = True
        run.approved_by = approved_by
        run.approved_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        log.info("WorkflowOrchestrator: run=%s APPROVED by %s", run_id, approved_by)
        return run

    async def reject(self, run_id: str, rejected_by: str = "human") -> WorkflowRun:
        """Cancel a run paused at the ApprovalGate; it never reaches the phases after PLAN.

        Raises ``KeyError`` for an unknown run, else as ``guards.reject_and_persist``.
        """
        run = self._runs.get(run_id)
        if run is None:
            raise KeyError(f"WorkflowRun {run_id!r} not found")
        await guards.reject_and_persist(self._get_checkpoint_store(), run, rejected_by)
        await mirror_run(run)
        log.info("WorkflowOrchestrator: run=%s REJECTED by %s", run_id, rejected_by)
        return run

    async def update_task(
        self,
        run_id: str,
        *,
        additional_instructions: str,
        operator: str | None = None,
    ) -> WorkflowRun:
        """Inject additional instructions into an in-flight run (no state change).

        Backs the bot's ``/redirect <run_id> <instruction>`` command and the
        ``POST /api/workflow/orchestrator/update-task/{run_id}`` endpoint. The
        latest instruction wins (idempotent overwrite), pre-existing metadata is
        preserved, and the run is checkpointed so the redirect survives a
        restart. Raises ``KeyError`` for an unknown run and ``ValueError`` for a
        terminal run or one with no original request.
        """
        run = self._runs.get(run_id)
        if run is None:
            raise KeyError(f"WorkflowRun {run_id!r} not found")
        if run.status in ("done", "failed", "cancelled"):
            raise ValueError(
                f"Run {run_id} is {run.status!r} (terminal) — cannot update_task"
            )
        if run._request is None:
            raise ValueError(
                f"Run {run_id} has no original request to update"
            )

        meta = dict(getattr(run._request, "metadata", None) or {})
        meta["additional_instructions"] = additional_instructions
        if operator is not None:
            meta["updated_by"] = operator
        meta["updated_at_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        run._request.metadata = meta

        log.info(
            "WorkflowOrchestrator: run=%s updated by %s (+%d chars of instructions)",
            run_id, operator, len(additional_instructions or ""),
        )
        await self._get_checkpoint_store().save(run)
        return run

    async def _notify_approval_gate(self, run: WorkflowRun, req: Any) -> None:
        """Push a Telegram approval-gate notification when a run pauses (Charter G1).

        Bridges the orchestrator's ApprovalGate to the bot's [Approve]/[Reject]
        callbacks. Always non-fatal: a notification failure must never break the
        pause itself.
        """
        try:
            goal = ""
            plan_steps: list[str] = []
            risk_reason = ""
            if run.plan is not None:
                goal = getattr(run.plan, "goal", "") or ""
                for step in (getattr(run.plan, "steps", None) or []):
                    if isinstance(step, dict):
                        plan_steps.append(str(step.get("description", "")))
                    else:
                        plan_steps.append(str(step))
                if getattr(run.plan, "requires_risky_review", False):
                    risk_reason = "Plan flagged for risky-module review"
            if not goal:
                goal = str(getattr(req, "request", "") or "")

            import telegram_service
            dispatcher = telegram_service.NotificationDispatcher()
            dispatcher.send_approval_gate(
                run_id=run.run_id,
                company_id=run.company_id,
                goal=goal,
                plan_steps=plan_steps,
                risk_reason=risk_reason,
            )
        except Exception as exc:  # noqa: BLE001 — notification is best-effort
            log.warning(
                "WorkflowOrchestrator: approval-gate notification failed for run=%s: %s",
                getattr(run, "run_id", "?"), exc,
            )

    async def _resolve_merge_decision(self, run: WorkflowRun) -> MergeDecision | None:
        """G5: resolve how a run should land from the company's DeliveryPolicy.

        Returns ``None`` when the run isn't tied to a company. Otherwise:
          * no repo wired         → ``awaiting_repo_connection`` (no approval)
          * first merge (no consent) → ``telegram_gate`` (requires approval)
          * consented + protected → ``open_pr``
          * consented + direct    → ``direct_push``
        """
        if not run.company_id:
            return None

        from services import company_graph_store as cgs
        store = cgs.get_company_graph_store()
        company = await store.get_company(run.company_id)
        if company is None:
            return None

        conn = getattr(company, "repo_connection", None)
        if conn is None:
            return MergeDecision(
                action="awaiting_repo_connection",
                requires_approval=False,
                reason="Company has no repo connection wired up yet.",
            )

        policy = getattr(conn, "policy", None)
        consent = bool(getattr(policy, "first_merge_consent", False))
        if not consent:
            return MergeDecision(
                action="telegram_gate",
                requires_approval=True,
                reason="First merge for this repo — operator consent required.",
            )

        mode = getattr(policy, "mode", "pr_required")
        if mode == "direct_push":
            return MergeDecision(
                action="direct_push",
                requires_approval=False,
                reason="Consented + direct-push policy.",
            )
        return MergeDecision(
            action="open_pr",
            requires_approval=False,
            reason="Consented + protected branch → open a PR.",
        )

    async def _record_first_merge_consent(self, run: WorkflowRun) -> None:
        """Persist first-merge consent once an operator approves a ``telegram_gate``.

        No-op when the run carries no merge decision, or the decision wasn't a
        first-merge gate (nothing to consent to).
        """
        decision = run.merge_decision
        if not decision or decision.get("action") != "telegram_gate":
            return

        from services import company_graph_store as cgs
        store = cgs.get_company_graph_store()
        company = await store.get_company(run.company_id)
        if company is None:
            return
        conn = getattr(company, "repo_connection", None)
        policy = getattr(conn, "policy", None) if conn else None
        if policy is None:
            return
        # DeliveryPolicy/RepoConnection/Company are frozen pydantic models, so
        # rebuild the chain via model_copy rather than mutating in place.
        new_policy = policy.model_copy(update={"first_merge_consent": True})
        new_conn = conn.model_copy(update={"policy": new_policy})
        new_company = company.model_copy(update={"repo_connection": new_conn})
        await store.update_company(new_company)
        log.info(
            "WorkflowOrchestrator: recorded first-merge consent for company=%s",
            run.company_id,
        )

    def get_run(self, run_id: str) -> WorkflowRun | None:
        return self._runs.get(run_id)

    def list_runs(
        self, limit: int = 50, *, owner_id: str | None = None
    ) -> list[dict[str, Any]]:
        """List recent runs.

        When ``owner_id`` is provided, only runs stamped with that ``user_id``
        are returned — the per-user scoping used by non-admin callers.  Pass
        ``owner_id=None`` (the default) for the admin/unscoped view.
        """
        runs = list(self._runs.values())
        if owner_id is not None:
            runs = [r for r in runs if r.user_id == owner_id]
        return [r.as_dict() for r in runs[-limit:]]

    # ── Default Phase Handlers ────────────────────────────────────────────────

    def _register_default_handlers(self) -> None:
        self._phase_handlers[Phase.CLASSIFY] = self._handle_classify
        self._phase_handlers[Phase.PLAN] = self._handle_plan
        self._phase_handlers[Phase.SELECT_SPECIALIST] = self._handle_select_specialist
        self._phase_handlers[Phase.PREFLIGHT] = self._handle_preflight
        self._phase_handlers[Phase.BIND_CONTEXT] = self._handle_bind_context
        self._phase_handlers[Phase.EXECUTE] = self._handle_execute
        self._phase_handlers[Phase.VERIFY] = self._handle_verify
        self._phase_handlers[Phase.JUDGE] = self._handle_judge
        self._phase_handlers[Phase.SUMMARIZE] = self._handle_summarize
        self._phase_handlers[Phase.PERSIST] = self._handle_persist
        self._phase_handlers[Phase.MONITOR] = self._handle_monitor

    async def _handle_classify(self, run: WorkflowRun, req: ExecutionRequest) -> None:
        """Determine domain and task type from the request text."""
        from agent.workflow import classify_domain

        domain = classify_domain(req.request)
        task_type = domain

        # Refine task type from keywords
        request_lower = req.request.lower()
        if any(kw in request_lower for kw in ("fix", "bug", "repair", "broken")):
            task_type = "bug_fix"
        elif any(kw in request_lower for kw in ("add", "implement", "feature", "new")):
            task_type = "feature"
        elif any(kw in request_lower for kw in ("refactor", "clean", "restructure")):
            task_type = "refactor"
        elif any(kw in request_lower for kw in ("review", "audit", "assess")):
            task_type = "review"
        elif any(kw in request_lower for kw in ("deploy", "release", "ship")):
            task_type = "release"

        complexity = "medium"
        if len(req.request) > 2000:
            complexity = "high"
        elif len(req.request) < 200:
            complexity = "low"

        run.classify = ClassifyOutput(
            domain=domain,
            task_type=task_type,
            complexity=complexity,
            confidence=0.85,
        )
        log.info("Classify: domain=%s type=%s complexity=%s", domain, task_type, complexity)

    async def _handle_plan(self, run: WorkflowRun, req: ExecutionRequest) -> None:
        """Generate a structured execution plan.

        Uses the LLM if available; falls back to a rule-based plan.
        """
        classify = run.classify
        domain = classify.domain if classify else "general"

        # Try LLM-based planning via the CRISPY engine
        try:
            from workflow.engine import get_engine
            from workflow.models import WorkflowBuildRequest as WfBuildReq

            engine = get_engine()
            wf_run = await engine.create_run(
                WfBuildReq(
                    request=req.request,
                    title=req.request[:80],
                )
            )
            # Extract plan from the CRISPY workflow run
            plan_artifact = engine._artifact_store.content_by_name(
                wf_run.run_id, "plan.md"
            )
            if plan_artifact:
                run.plan = PlanOutput(
                    goal=req.request[:200],
                    steps=[{"description": s} for s in plan_artifact.split("\n") if s.strip()][:20],
                    estimated_files=[],
                    requires_risky_review="risky" in req.request.lower(),
                    requires_approval=True,
                )
                return
        except Exception as exc:
            log.debug("LLM planning unavailable, using rule-based: %s", exc)

        # Rule-based fallback
        steps = []
        if domain == "security":
            steps = [
                {"description": "Identify the security vulnerability or pattern"},
                {"description": "Implement the fix with minimal changes"},
                {"description": "Add or update security tests"},
                {"description": "Verify no regressions with pytest -x"},
            ]
        elif domain == "testing":
            steps = [
                {"description": "Analyze test failures and identify root cause"},
                {"description": "Fix tests — never mock to hide real failures"},
                {"description": "Run pytest -x to confirm all pass"},
            ]
        elif domain == "docs":
            steps = [
                {"description": "Identify docs that need updating"},
                {"description": "Update docs with accurate, current information"},
                {"description": "Verify no dead links or placeholder content"},
            ]
        else:
            steps = [
                {"description": "Analyze the codebase to understand the current state"},
                {"description": "Implement the requested change with minimal, correct code"},
                {"description": "Add or update tests"},
                {"description": "Run pytest -x and confirm all pass"},
                {"description": "Update docs/changelog.md"},
            ]

        run.plan = PlanOutput(
            goal=req.request[:200],
            steps=steps,
            estimated_files=[],
            requires_risky_review="risky" in req.request.lower(),
            requires_approval=True,
        )

    async def _handle_select_specialist(self, run: WorkflowRun, req: ExecutionRequest) -> None:
        """Select the best specialist(s) for the classified domain."""
        classify = run.classify
        domain = classify.domain if classify else "general"
        specialist_ids: list[str] = []
        specialist_names: list[str] = []
        families: list[str] = []

        # Try to find specialists via Company Graph
        if req.company_id:
            try:
                from services.specialist import get_specialist_service
                svc = get_specialist_service()
                specialists = await svc.list_specialists(req.company_id)
                if specialists:
                    # Match by domain/system type
                    for s in specialists:
                        if domain in (s.system_types or []):
                            specialist_ids.append(s.id)
                            specialist_names.append(s.name)
                            families.append(s.family.value if hasattr(s.family, 'value') else str(s.family))
                    if specialist_ids:
                        run.specialist = SpecialistSelection(
                            specialist_ids=specialist_ids[:3],
                            specialist_names=specialist_names[:3],
                            families=families[:3],
                            routing_reason=f"Matched {len(specialist_ids)} specialist(s) for domain={domain}",
                        )
                        return
            except Exception as exc:
                log.debug("Specialist lookup via Company Graph failed: %s", exc)

        # Fallback: agent store lookup
        try:
            from agents.store import get_agent_store
            agent_store = get_agent_store()
            all_agents = await agent_store.list_all(limit=50)
            candidates = [
                a for a in all_agents
                if domain in (a.tags or []) or getattr(a, 'domain', None) == domain
            ]
            if candidates:
                best = max(candidates, key=lambda a: getattr(a, 'last_used_at', 0) or 0)
                run.specialist = SpecialistSelection(
                    specialist_ids=[best.agent_id],
                    specialist_names=[best.name],
                    families=[getattr(best, 'domain', 'general')],
                    routing_reason=f"Agent store match: {best.name}",
                )
                return
        except Exception as exc:
            log.debug("Agent store lookup failed: %s", exc)

        # Default: no specialist found
        run.specialist = SpecialistSelection(
            specialist_ids=[],
            specialist_names=["default-agent"],
            families=["general"],
            routing_reason=f"No domain specialist for '{domain}'; using default runtime",
        )

    async def _handle_preflight(self, run: WorkflowRun, req: ExecutionRequest) -> None:
        """Run doctor checks before execution."""
        issues: list[dict[str, str]] = []
        warnings: list[dict[str, str]] = []
        provider_health: dict[str, bool] = {}
        git_ready = False
        workspace_ok = False

        try:
            from agent.doctor import DirectChatDoctor
            # Preflight must validate the SAME credentials execution will use —
            # the caller's token — so a green preflight reflects the caller's
            # real GitHub access. Fall back to the env token only for internal
            # system runs (no user_id), matching _handle_execute.
            github_token = req.github_token
            if github_token is None and req.user_id is None:
                github_token = os.environ.get("GH_TOKEN") or os.environ.get("GH_PAT") or os.environ.get("GITHUB_TOKEN")
            doctor = DirectChatDoctor(github_token=github_token)
            report = await doctor.check_all()

            ready = report.ready
            for issue in report.issues:
                entry = {"code": issue.code, "message": issue.message, "hint": issue.fix_hint or ""}
                if issue.code in {"missing_git_binary", "invalid_github_token", "git_repo_access"}:
                    issues.append(entry)
                else:
                    warnings.append(entry)

            git_ready = not any(
                i["code"] in {"missing_git_binary", "invalid_github_token", "git_repo_access"}
                for i in issues
            )
            workspace_ok = True
        except Exception as exc:
            log.warning("Preflight via doctor failed: %s", exc)
            ready = True  # Proceed if doctor is unavailable
            warnings.append({"code": "doctor_unavailable", "message": str(exc), "hint": ""})

        # Check provider health
        try:
            from router.health import check_all_providers
            provider_health = await check_all_providers()
        except Exception:
            provider_health = {"default": True}

        run.preflight = PreflightReport(
            ready=ready,
            issues=issues,
            warnings=warnings,
            provider_health=provider_health,
            git_ready=git_ready,
            workspace_ok=workspace_ok,
        )

        if issues:
            log.warning("Preflight: %d blocking issue(s) found", len(issues))
            for issue in issues:
                log.warning("  - %s: %s", issue["code"], issue["message"])

    async def _handle_bind_context(self, run: WorkflowRun, req: ExecutionRequest) -> None:
        """Resolve and bind skills, memory, and Company Graph context."""
        skill_ids: list[str] = []
        memory_keys: list[str] = []
        company_graph: dict[str, Any] = {}
        loop = asyncio.get_event_loop()

        # Skill bindings — recommend_for_company is synchronous; run in executor
        # so it cannot block the event loop and prevent asyncio.wait_for cancellation.
        try:
            from services.skill_bindings import get_skill_bindings
            sb = get_skill_bindings()
            classify = run.classify
            domain = classify.domain if classify else "general"
            families = list(run.specialist.families) if run.specialist else []
            recommended = await asyncio.wait_for(
                loop.run_in_executor(
                    None,
                    lambda: sb.recommend_for_company(
                        system_types=[domain], specialist_families=families
                    ),
                ),
                timeout=10.0,
            )
            skill_ids = [
                r["skill_id"] for r in recommended
                if r.get("is_enabled", True) and r.get("skill_id")
            ]
            log.info(
                "BindContext: resolved %d skill(s) for domain=%s families=%s",
                len(skill_ids), domain, families,
            )
        except Exception as exc:
            log.debug("Skill binding failed (non-fatal): %s", exc)

        # Load Company Graph if company_id provided
        if req.company_id:
            try:
                from services.company_graph_store import CompanyGraphStore
                store = CompanyGraphStore()
                company = await asyncio.wait_for(
                    store.get_company(req.company_id), timeout=8.0
                )
                if company:
                    company_graph = company.model_dump() if hasattr(company, 'model_dump') else {}
            except Exception as exc:
                log.debug("Company Graph load failed (non-fatal): %s", exc)

        # Load user memory — synchronous; run in executor
        if req.user_id:
            try:
                from agent.user_memory import UserMemoryStore
                mem_store = UserMemoryStore()
                memories = await asyncio.wait_for(
                    loop.run_in_executor(None, lambda: mem_store.recall_all(req.user_id)),
                    timeout=8.0,
                )
                memory_keys = list(memories.keys()) if memories else []
            except Exception:
                pass

        run.bound_context = BoundContext(
            skill_ids=skill_ids,
            memory_keys=memory_keys,
            company_graph_snapshot=company_graph,
            workspace_path=os.getcwd(),
        )

    async def _handle_execute(self, run: WorkflowRun, req: ExecutionRequest) -> None:
        """Execute the plan via the selected specialist(s)."""
        plan = run.plan
        specialist = run.specialist
        bound = run.bound_context

        if plan is None:
            run.execution = ExecutionResult(output="No plan to execute")
            return

        # Execute the FULL user request, not the truncated plan.goal (which is
        # only a 200-char summary).  Dropping the tail would lose file names,
        # constraints, and acceptance criteria for long requests.  The plan goal
        # is included as a header for context.
        instruction = req.request
        if plan.goal and plan.goal.strip() and plan.goal[:200] != req.request[:200]:
            instruction = f"Goal: {plan.goal}\n\nFull request:\n{req.request}"

        # Delegates to the module-level _resolve_brain_provider (#522), which is
        # independently unit-tested and supports env override + failover via
        # exclude_base_urls.

        # ── CEO routing: medium/high complexity fans out via CEODispatcher ────
        complexity = (run.classify.complexity if run.classify else "medium") or "medium"
        if complexity in ("medium", "high"):
            try:
                ceo = _get_ceo_dispatcher()
                workspace = req.worktree_path or __import__("os").getcwd()
                ceo_result = await ceo.delegate(
                    goal=plan.goal or req.request,
                    request=req.request,
                    complexity=complexity,
                    domain=run.classify.domain if run.classify else "general",
                    workspace_root=workspace,
                    specialists=specialist.specialist_ids if specialist else [],
                    max_steps=req.max_steps,
                    # Role memory per requesting user; does not change ledger,
                    # push-token or runner ownership (those still see no user_id).
                    memory_owner=req.user_id,
                )
                run.llm_provenance["ceo_verdict"] = ceo_result.verdict
                if ceo_result.verdict == "OK":
                    # Populate ExecutionResult from CEO fanout result.
                    changed = []
                    for sp in (ceo_result.specialists or []):
                        changed.extend(sp.get("changed_files", []) if isinstance(sp, dict) else [])
                    run.execution = ExecutionResult(
                        output=ceo_result.summary or "",
                        changed_files=changed,
                        duration_ms=int((ceo_result.total_duration_s or 0) * 1000),
                    )
                    _record_ceo_fallback("ceo_ok")
                    return
                # Non-OK verdict — fall through to AgentRunner.
                _record_ceo_fallback("verdict_non_ok")
            except (ConnectionError, TimeoutError, OSError) as _ceo_exc:
                log.warning("CEO dispatcher transport error (%s), falling back to AgentRunner", _ceo_exc)
                _record_ceo_fallback("transport_error")
            except Exception:
                # Unexpected exception — propagate so the bug is visible.
                raise
        else:
            _record_ceo_fallback("ceo_low_complexity_bypass")

        # Try AgentRunner for actual execution (bypass deprecation via flag)
        try:
            from agent.loop import AgentRunner
            import os as _os
            import services.workflow_orchestrator as _wo

            # Set the bypass token so AgentRunner.run() doesn't block us.
            # Uses ContextVar for async/coroutine safety.
            _token = _wo._BYPASS.set(True)
            try:
                # Use the caller's GitHub token so the workflow acts with the
                # user's own repo permissions. Only fall back to the server-wide
                # token for internal/system runs (no user_id) — never let a
                # user-initiated run borrow the service account's repo access.
                gh_token = _resolve_push_token(req.github_token, req.user_id)
                # Provider failover (#522): on each retry we exclude the base
                # URLs that already failed so _resolve_brain_provider returns the
                # NEXT provider in priority order. Failed URLs accumulate on the
                # run across phase retries.
                _prev_failed = run.llm_provenance.get("_failed_execute", "")
                failed_urls: set[str] = (
                    set(u for u in _prev_failed.split(",") if u) if _prev_failed else set()
                )
                brain_base, brain_headers, brain_model = await _resolve_brain_provider(
                    exclude_base_urls=failed_urls,
                )
                # Record provider provenance for failover tracking.
                run.llm_provenance["execute"] = (brain_model or brain_base.split("/")[-1] or "unknown")
                runner = AgentRunner(
                    display_name="Workflow agent",
                    ollama_base=brain_base,
                    provider_headers=brain_headers,
                    workspace_root=_os.getcwd(),
                    github_token=gh_token,
                    email=req.user_id,
                    owner=req.user_id,
                )
                try:
                    result = await runner.run(
                        instruction=instruction,
                        history=[],
                        requested_model=brain_model,
                        auto_commit=False,
                        max_steps=req.max_steps,
                        user_id=req.user_id,
                        session_id=req.session_id,
                    )
                except Exception:
                    # Mark this provider's URL as failed so the retry (driven by
                    # _run_phase_with_timeout) fails over to the next provider,
                    # then re-raise so the retry loop actually fires.
                    failed_urls.add(brain_base.rstrip("/"))
                    run.llm_provenance["_failed_execute"] = ",".join(sorted(failed_urls))
                    raise
                run.execution = ExecutionResult(
                    output=result.get("summary", ""),
                    changed_files=[
                        f for step in result.get("steps", [])
                        for f in step.get("changed_files", [])
                    ],
                    tool_calls=[],
                    artifacts=[result.get("judge", {})],
                    duration_ms=0,
                )
            finally:
                _wo._BYPASS.reset(_token)
        except Exception as exc:
            log.exception("Execution failed (attempt provider=%s): %s",
                          run.llm_provenance.get("execute"), exc)
            # Re-raise so _run_phase_with_timeout's retry/backoff + provider
            # failover loop engages. Only the final exhausted attempt should
            # surface as a failed run (handled by the retry wrapper).
            raise

    async def _handle_verify(self, run: WorkflowRun, req: ExecutionRequest) -> None:
        """Verify execution results."""
        execution = run.execution
        if execution is None:
            run.verification = VerificationResult(passed=False, issues=["No execution result to verify"])
            return

        checks: list[dict[str, Any]] = []
        passed = True
        pr_verified = False

        # Only code-editing task types must change files. Read-only work
        # (review/audit/research/docs queries) legitimately produces useful
        # output with zero changed files — requiring edits would always fail it.
        _EDITING_TASK_TYPES = {"bug_fix", "feature", "refactor", "release"}
        task_type = run.classify.task_type if run.classify else "general"
        edits_expected = task_type in _EDITING_TASK_TYPES

        # Check for changed files
        if execution.changed_files:
            checks.append({"check": "files_changed", "passed": True, "detail": f"{len(execution.changed_files)} file(s)"})
        elif edits_expected:
            checks.append({"check": "files_changed", "passed": False, "detail": "No files changed"})
            passed = False
        else:
            # Read-only task: success requires meaningful output instead.
            has_output = bool((execution.output or "").strip())
            checks.append({
                "check": "read_only_output",
                "passed": has_output,
                "detail": f"{task_type}: produced output" if has_output else f"{task_type}: empty output",
            })
            if not has_output:
                passed = False

        # Check judge verdict from execution
        judge_data = None
        if execution.artifacts:
            for art in execution.artifacts:
                if isinstance(art, dict) and art.get("verdict"):
                    judge_data = art
                    break

        if judge_data:
            verdict = judge_data.get("verdict", "BLOCKED")
            checks.append({"check": "judge_verdict", "passed": verdict in ("APPROVED", "APPROVED_WITH_CONDITIONS"), "detail": verdict})
            if verdict not in ("APPROVED", "APPROVED_WITH_CONDITIONS"):
                passed = False

        # Try to verify PR if GitHub token available. Use the caller's token
        # (same as preflight/execute) so verification reflects the caller's
        # access; env fallback only for internal/system runs (no user_id).
        github_token = _resolve_push_token(req.github_token, req.user_id)
        if github_token and execution.output:
            import re
            pr_matches = re.findall(r'github\.com/([^/]+/[^/]+)/pull/(\d+)', execution.output)
            if pr_matches:
                try:
                    from agent.safe_agency import verify_pr_exists
                    owner_repo, pr_number = pr_matches[0]
                    owner, repo = owner_repo.split("/", 1)
                    pr_verified = await verify_pr_exists(github_token, owner, repo, int(pr_number))
                    checks.append({"check": "pr_exists", "passed": pr_verified, "detail": f"PR #{pr_number}"})
                except Exception:
                    checks.append({"check": "pr_exists", "passed": False, "detail": "Verification error"})

        run.verification = VerificationResult(
            passed=passed,
            checks=checks,
            test_results={},
            pr_verified=pr_verified,
            issues=[] if passed else ["Verification failed"],
        )

    async def _handle_judge(self, run: WorkflowRun, req: ExecutionRequest) -> None:
        """Issue final pass/fail verdict."""
        verification = run.verification
        execution = run.execution

        if verification is None or execution is None:
            run.judge = JudgeVerdict(verdict="BLOCKED", notes="Missing verification or execution data")
            return

        if verification.passed and execution.output and len(execution.output) > 10:
            run.judge = JudgeVerdict(
                verdict="APPROVED",
                security="PASS",
                correctness="PASS",
                notes="All checks passed. Output produced.",
            )
        elif verification.passed:
            run.judge = JudgeVerdict(
                verdict="APPROVED_WITH_CONDITIONS",
                security="PASS",
                correctness="WARN",
                notes="Verification passed but output is minimal.",
            )
        else:
            run.judge = JudgeVerdict(
                verdict="REJECTED",
                security="WARN",
                correctness="FAIL",
                notes=f"Verification failed: {', '.join(verification.issues)}",
            )

    async def _handle_summarize(self, run: WorkflowRun, req: ExecutionRequest) -> None:
        """Produce a human-readable summary with evidence."""
        judge = run.judge
        execution = run.execution
        classify = run.classify

        verdict_text = judge.verdict if judge else "UNKNOWN"
        output_text = execution.output if execution else ""
        domain = classify.domain if classify else "general"

        summary = (
            f"[{verdict_text}] {domain}: {req.request[:100]}"
        )
        if execution and execution.changed_files:
            summary += f" — {len(execution.changed_files)} file(s) changed"

        next_steps: list[str] = []
        if judge and judge.verdict in ("APPROVED", "APPROVED_WITH_CONDITIONS"):
            next_steps.append("Merge changes and deploy")
        elif judge and judge.verdict == "REJECTED":
            next_steps.append("Review failures and retry with corrections")
            if judge.notes:
                next_steps.append(f"Issue: {judge.notes}")
        else:
            next_steps.append("Manual review required")

        evidence: list[dict[str, Any]] = []
        if execution:
            evidence.append({
                "type": "execution_output",
                "summary": output_text[:500] if output_text else "(no output)",
                "files": execution.changed_files,
            })

        run.summary = SummaryOutput(
            summary=summary,
            next_steps=next_steps,
            evidence=evidence,
        )

    async def _handle_persist(self, run: WorkflowRun, req: ExecutionRequest) -> None:
        """Persist results to Company Graph and durable storage."""
        company_updated = False
        events_written = 0
        artifact_paths: list[str] = []

        # Update Company Graph if company_id provided
        if req.company_id and run.summary:
            try:
                from datetime import datetime, timezone
                from services.company_graph_store import CompanyGraphStore
                store = CompanyGraphStore()
                company = await store.get_company(req.company_id)
                if company:
                    # `Company` is a frozen, extra="forbid" model with no
                    # `activity_log` field, so we cannot mutate it in place.
                    # Record workflow activity in the existing mutable
                    # `integration_config` dict and bump `last_activity`, then
                    # persist a copy via model_copy (respects the contract).
                    cfg = dict(company.integration_config or {})
                    activity = list(cfg.get("workflow_activity", []))
                    activity.append({
                        "run_id": run.run_id,
                        "timestamp": run.started_at,
                        "verdict": run.judge.verdict if run.judge else "UNKNOWN",
                        "summary": run.summary.summary,
                    })
                    # Cap the log so it can't grow unbounded.
                    cfg["workflow_activity"] = activity[-50:]
                    updated = company.model_copy(update={
                        "integration_config": cfg,
                        "last_activity": datetime.now(timezone.utc),
                    })
                    await store.update_company(updated)
                    # Verify the round-trip: some backends (e.g. the SQLite
                    # fallback) don't persist integration_config/last_activity,
                    # so only report success if the activity actually survived.
                    # (It is always durably recorded in the session event log
                    # below regardless of backend.)
                    verify = await store.get_company(req.company_id)
                    company_updated = bool(
                        verify and (verify.integration_config or {}).get("workflow_activity")
                    )
                    if not company_updated:
                        log.info(
                            "Company Graph activity not persisted by backend "
                            "(recorded in session event log instead)."
                        )
            except Exception as exc:
                log.warning("Company Graph persist failed (non-fatal): %s", exc)

        # Write session events
        if req.session_id:
            try:
                from agent.state import AgentSessionStore
                store = AgentSessionStore()
                store.append_event(req.session_id, "workflow_complete", run.as_dict())
                events_written = 1
            except Exception as exc:
                log.debug("Session event write failed (non-fatal): %s", exc)

        run.persist = PersistOutput(
            company_graph_updated=company_updated,
            session_events_written=events_written,
            artifact_paths=artifact_paths,
        )

    async def _handle_monitor(self, run: WorkflowRun, req: ExecutionRequest) -> None:
        """Log KPIs for autonomous operation tracking."""
        run.monitor = MonitorOutput(
            time_to_pickup_ms=0,
            time_to_first_heartbeat_ms=0,
            time_to_resolution_ms=0,
            specialist_utilization={},
            errors=[run.error] if run.error else [],
        )
        log.info(
            "WorkflowOrchestrator KPI: run=%s verdict=%s",
            run.run_id,
            run.judge.verdict if run.judge else "UNKNOWN",
        )


class _NoopStore:
    """No-op checkpoint store when the real one is unavailable."""
    async def save(self, run: Any) -> None:
        pass
    async def restore_in_flight_runs(self) -> list[dict[str, Any]]:
        return []


# ── Singleton ─────────────────────────────────────────────────────────────────

_orchestrator: WorkflowOrchestrator | None = None


def get_workflow_orchestrator() -> WorkflowOrchestrator:
    """Return the shared WorkflowOrchestrator singleton."""
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = WorkflowOrchestrator()
    return _orchestrator


def reset_orchestrator() -> None:
    """Reset the singleton (test helper)."""
    global _orchestrator
    _orchestrator = None
