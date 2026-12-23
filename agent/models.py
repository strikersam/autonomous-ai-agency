"""models.py — Pydantic models for agent I/O contracts."""
from __future__ import annotations

import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

# ---------------------------------------------------------------------------
# Event log  (append-only session journal)
# ---------------------------------------------------------------------------

EventType = Literal[
    # Existing agent session events
    "user_message",
    "assistant_message",
    "tool_call",
    "tool_result",
    "step_start",
    "step_complete",
    "compaction",
    "compaction_failed",
    "error",
    # CRISPY workflow engine events
    "workflow_created",
    "workflow_done",
    "workflow_cancelled",
    "workflow_resumed",
    "phase_started",
    "phase_complete",
    "phase_failed",
    "gate_created",
    "gate_approved",
    "gate_rejected",
    "slices_registered",
    "slice_started",
    "slice_complete",
    "slice_failed",
    # Empirical verification / spec-approval gate events
    "empirical_verify_failed",
    "spec_awaiting_approval",
    "verification_failed",
]


class AgentEvent(BaseModel):
    """A single entry in the session's append-only event log.

    Inspired by Anthropic's Managed Agents architecture: the session is a
    durable event log that lives *outside* Claude's context window.  The
    harness queries it with ``getEvents(from_position)`` to reconstruct
    whatever slice of history the model needs for the current turn.
    """

    event_type: EventType
    payload: dict[str, Any] = Field(default_factory=dict)
    timestamp: str = ""       # filled by AgentSessionStore
    position: int = 0         # filled by AgentSessionStore (monotonic)


class AgentStep(BaseModel):
    id: int = Field(..., ge=1)
    description: str = Field(..., min_length=1)
    files: list[str] = Field(default_factory=list)
    type: Literal["edit", "create", "analyze", "github"]
    # Planner-annotated fields (optional — older plans without them still validate)
    risky: bool = False          # True when step touches a security-sensitive module
    acceptance: str = ""         # How to verify this step succeeded
    # Placeholder names the planner put in ``files``; the executor picks real ones (agent/step_files.py)
    file_hints: list[str] = Field(default_factory=list)


class AgentPlan(BaseModel):
    goal: str = Field(..., min_length=1)
    steps: list[AgentStep] = Field(default_factory=list)  # truncated by max_steps in loop.py
    risks: list[str] = Field(default_factory=list)
    requires_risky_review: bool = False  # True when any step touches admin_auth, key_store, agent/tools


# Tools with a hardcoded branch in AgentRunner._dispatch_tool_unguarded.
# Registry-backed tools are NOT listed here — see _known_tool_names below for
# why enumerating them statically is the bug this set used to cause.
CORE_TOOL_NAMES: frozenset[str] = frozenset({
    "read_file",
    "get_overview",
    "get_context",
    "get_risk",
    "get_why",
    "head_file",      # JIT retrieval: first N lines only
    "file_index",     # JIT retrieval: lightweight file list with sizes
    "write_file",
    "apply_diff",
    "list_files",
    "search_code",
    "recall_memory",
    "save_memory",
    "spawn_subagent",
    "run_code",       # Code Mode: batched read-only calls (agent/code_mode.py)
    "save_snippet",   # Code Mode phase 5: store a run_code program (agent/code_mode_snippets.py)
    "github_read_repo_file",
    "github_list_repos",
    "github_list_branches",
    "github_create_branch",
    "github_commit_changes",
    "github_open_pull_request",
    "github_merge_pull_request",
    "github_get_issue",
    "github_comment_on_issue",
    "github_close_issue",
    "run_command",
    "clone_repo",
    "git_status",
    "git_diff",
    "git_create_branch",
    "git_commit",
    "git_push",
    "delete_workspace",
    "finish",
    # Advertised to the executor by harness_enrichment.ALWAYS_TOOLS and
    # dispatched by name; they were missing here, so every selection was
    # rejected as a tool-selection failure.
    "execute_skill",
    "recommend_skills",
})


def _known_tool_names() -> frozenset[str]:
    """Core tools plus whatever the capability registry currently exposes.

    A static list here was a trap: registering a tool and advertising it in the
    prompt are two steps that live elsewhere, so a tool could be offered to the
    model and then rejected at parse time. That is not a soft failure — the
    executor counts it as a tool-selection error and fails the step after four
    of them. Web Reach (``fetch_url``, ``web_search``, ``youtube_transcript``,
    ``fetch_rss``) was unreachable this way despite being registered and
    advertised.

    Resolved per call rather than at import time because the registry is
    populated lazily, and read through a broad except because an unavailable
    registry must narrow validation, never break parsing.
    """
    try:
        from agent.capability_registry import get_tool_registry

        registry = get_tool_registry()
        if registry is not None:
            return CORE_TOOL_NAMES | {t.name for t in registry.list_all()}
    except Exception:  # noqa: BLE001 - validation must not depend on the registry
        pass
    return CORE_TOOL_NAMES


class ToolCall(BaseModel):
    """One tool selection parsed from the executor model's JSON response."""

    tool: str
    args: dict[str, Any] = Field(default_factory=dict)

    @field_validator("tool", mode="before")
    @classmethod
    def _strip_namespace_prefix(cls, value: Any) -> Any:
        """Map ``mcp.container.run_command`` style names onto the real tool.

        Models trained on MCP naming prepend a server namespace. When the last
        ``.``/``/``/``:`` segment is a tool we can dispatch, use it; otherwise
        leave the value for the validator below to reject with the valid list.
        """
        if not isinstance(value, str):
            return value
        name = value.strip()
        known = _known_tool_names()
        if name in known:
            return name
        tail = re.split(r"[./:]", name)[-1].strip()
        return tail if tail in known else name

    @field_validator("tool")
    @classmethod
    def _tool_must_be_dispatchable(cls, value: str) -> str:
        """Reject names with no dispatch path, accept everything reachable."""
        known = _known_tool_names()
        if value not in known:
            raise ValueError(
                f"unknown tool {value!r}; expected one of: {', '.join(sorted(known))}"
            )
        return value


class VerificationResult(BaseModel):
    status: Literal["pass", "fail"]
    issues: list[str] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)

    @field_validator("issues", mode="before")
    @classmethod
    def coerce_issues_to_str(cls, v: Any) -> list[str]:
        if not isinstance(v, list):
            return []
        result = []
        for item in v:
            if isinstance(item, str):
                result.append(item)
            elif isinstance(item, dict):
                text = item.get("issue") or item.get("description") or item.get("message") or str(item)
                result.append(str(text))
            else:
                result.append(str(item))
        return result


class AgentRunRequest(BaseModel):
    instruction: str = Field(..., min_length=1, max_length=8000)
    model: str | None = None
    provider_id: str | None = Field(default=None, max_length=64)
    workspace_id: str | None = Field(default=None, max_length=64)
    auto_commit: bool = False
    max_steps: int = Field(default=10, ge=1, le=20)


class AgentSessionCreateRequest(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    provider_id: str | None = Field(default=None, max_length=64)
    workspace_id: str | None = Field(default=None, max_length=64)


class AgentSessionMessage(BaseModel):
    role: Literal["user", "assistant", "system"]
    content: str


class AgentSession(BaseModel):
    session_id: str
    title: str
    provider_id: str | None = None
    workspace_id: str | None = None
    repo_url: Optional[str] = None
    repo_ref: Optional[str] = None
    active_objective: Optional[str] = None
    last_branch: Optional[str] = None
    resume_payload: Optional[dict[str, Any]] = None
    metadata: Optional[dict[str, Any]] = Field(default_factory=dict)
    owner_id: str = ""   # email of the creating user; enforced on load in /agent/chat
    created_at: str
    updated_at: str
    history: list[AgentSessionMessage] = Field(default_factory=list)
    last_plan: AgentPlan | None = None
    last_result: dict[str, Any] | None = None
    # Total events appended to the durable event log for this session.
    # Used by the harness to know the current log position without loading all events.
    event_count: int = 0

class ResumeRequest(BaseModel):
    action: Literal["approve", "clarify", "cancel"]
    input: Optional[str] = None


class SubAgentConfig(BaseModel):
    """Declarative configuration for a specialized sub-agent role.

    Each sub-agent gets its own model, tool allowlist, and instruction prompt
    so the orchestrator can route to the cheapest capable model per phase.

    Fields:
        role:       Logical role name ("file_picker", "planner", "editor", "reviewer").
        model:      Ollama model name to use for this role (e.g. "qwen3-coder:7b").
        tool_names: Allowlist of tools this sub-agent may call (empty = all tools).
        instruction: Custom system prompt for this role (overrides the default).
        max_steps:   Max execution steps for this sub-agent (default: 5).
    """

    role: str = Field(..., min_length=1, max_length=64)
    model: str = Field(default="", description="Ollama model for this role; empty = inherit from parent")
    tool_names: list[str] = Field(default_factory=list, description="Allowlist of tools; empty = all tools")
    instruction: str = Field(default="", description="Custom system prompt; empty = use role default")
    max_steps: int = Field(default=5, ge=1, le=50)
