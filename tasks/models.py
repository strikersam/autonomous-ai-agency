"""tasks/models.py — Pydantic models for the task/issue system."""

from __future__ import annotations

import time
import secrets
from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, Field, StringConstraints, field_validator

from tasks.verification import MAX_TAGS, TaskVerification


class TaskStatus(str, Enum):
    TODO                 = "todo"
    IN_PROGRESS          = "in_progress"
    IN_REVIEW            = "in_review"
    BLOCKED              = "blocked"
    NEEDS_CLARIFICATION  = "needs_clarification"
    DONE                 = "done"
    FAILED               = "failed"
    WONT_DO              = "wont_do"   # human declined the work (terminal, reopenable)


class TaskPriority(str, Enum):
    LOW    = "low"
    MEDIUM = "medium"
    HIGH   = "high"
    URGENT = "urgent"


def _coerce_ts(v: Any) -> Any:
    """Coerce ISO-8601 datetime strings (from DB) to float timestamps."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v).timestamp()
        except (ValueError, TypeError):
            pass
        try:
            return float(v)
        except (ValueError, TypeError):
            pass
    return v


class ExecutionLogEntry(BaseModel):
    """Single entry in a task's execution log."""
    timestamp: Union[str, float] = Field(default_factory=time.time)
    event_type: str = "event"
    level: str = "info"           # info | warning | error
    message: str
    actor: str | None = None
    task_status: TaskStatus | None = None
    runtime_id: str | None = None
    model_used: str | None = None
    tokens: int | None = None
    raw_trace: dict[str, Any] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("timestamp", mode="before")
    @classmethod
    def _coerce_timestamp(cls, v: Any) -> Any:
        return _coerce_ts(v)

    def get(self, key: str, default: Any = None) -> Any:
        """Dict-compatible accessor.

        Log entries are serialized to/from dicts in many places; exposing a
        ``.get`` lets call sites treat an entry uniformly whether it's a typed
        ``ExecutionLogEntry`` or a raw dict.
        """
        return getattr(self, key, default)


class TaskComment(BaseModel):
    """Comment or reply on a task."""
    comment_id: str = Field(default_factory=lambda: f"cmt_{secrets.token_hex(6)}")
    author: str                   # user email or "agent:<agent_id>"
    body: str = Field(..., min_length=1, max_length=10_000)
    created_at: Union[str, float] = Field(default_factory=time.time)
    reply_to: str | None = None   # parent comment_id for threads
    # "edits": a diff kept for people (runtimes/adapters/kept_edits.py), never sent to an agent.
    kind: str | None = Field(default=None, max_length=32)

    @field_validator("created_at", mode="before")
    @classmethod
    def _coerce_ts(cls, v: Any) -> Any:
        return _coerce_ts(v)


class ApprovalCheckpoint(BaseModel):
    """Human approval gate in a task's execution."""
    checkpoint_id: str = Field(default_factory=lambda: f"chk_{secrets.token_hex(6)}")
    description: str
    required: bool = True
    approved: bool | None = None    # None = pending
    approved_by: str | None = None
    approved_at: Union[str, float, None] = None
    reason: str | None = None       # approval or rejection reason

    @field_validator("approved_at", mode="before")
    @classmethod
    def _coerce_ts(cls, v: Any) -> Any:
        return _coerce_ts(v)


class Task(BaseModel):
    """Full task/issue document."""

    # Identity
    task_id: str = Field(default_factory=lambda: f"task_{secrets.token_hex(8)}")
    owner_id: str = Field(..., description="ID of the user who created this task")
    title: str = Field(..., min_length=1, max_length=512)
    description: str = Field(default="", max_length=32_000)

    # Agent assignment
    agent_id: str | None = None     # assigned agent profile id
    runtime_id: str | None = None   # preferred runtime
    model_preference: str | None = None

    # Onboarded company this task is bound to (roadmap ★5 — E2B sandbox
    # integration). When set AND E2B is enabled, the TaskExecutionCoordinator
    # resolves the company's RepoConnection and passes repo_url /
    # base_branch / github_token into the runtime spec so the agent runs
    # against the real company repo inside the sandbox instead of the
    # agency's own checkout. ``None`` (the default) preserves the legacy
    # "run against the agency checkout" behaviour with zero change.
    company_id: str | None = None

    # Goal ancestry (adapted from Paperclip): why this task exists. ``goal`` is
    # this task's own purpose. ``goal_chain`` holds its ancestors' goals, root
    # first, copied from the parent at creation by ``inherit_goal`` so the
    # runtime prompt can show the whole "why" without walking the store.
    parent_task_id: str | None = None
    goal: str | None = Field(default=None, max_length=2000)
    goal_chain: list[str] = Field(default_factory=list)

    # Classification
    status: TaskStatus = TaskStatus.TODO
    priority: TaskPriority = TaskPriority.MEDIUM
    task_type: str = Field(default="general", max_length=64)
    tags: list[str] = Field(default_factory=list)

    # Agile
    story_points: int | None = None   # Fibonacci estimate: 1/2/3/5/8/13
    sprint_id: str | None = None      # links to an AgileSprint ID

    # Scheduling
    due_date: Union[str, float, None] = None   # epoch timestamp

    # Prompt / instructions
    prompt: str = Field(default="", max_length=32_000,
                        description="Specific instruction sent to the agent")

    # Approval
    requires_approval: bool = False
    approval_checkpoints: list[ApprovalCheckpoint] = Field(default_factory=list)
    # Pre-execution approval gate (Autonomy Charter Gate Matrix). When
    # ``requires_approval`` is True the task must NOT run until a human approves:
    # the dispatcher parks it (clears ``pending_agent_run``) and ``approve_execution()``
    # flips this True to re-queue it. This is distinct from ``approval_checkpoints``,
    # which review COMPLETED work *after* execution.
    execution_approved: bool = False
    # Rule 49: the independent verifier's report (verdict, what was checked,
    # defects found, fixes, evidence). DONE requires a PASS/PASS+NOTES here
    # while TASK_VERIFICATION_REQUIRED is on — see tasks/verification.py.
    verification: TaskVerification | None = None

    # Execution tracking
    execution_log: list[ExecutionLogEntry] = Field(default_factory=list)
    pending_agent_run: bool = False
    # Unix time before which the dispatcher must not pick this task up again: set by
    # the re-queue backoff so retries spread across an outage instead of burning
    # every attempt (and a workspace upload each) inside it. None = no deferral.
    retry_not_before: float | None = None
    last_runtime_id: str | None = None
    last_model_used: str | None = None
    tokens_used: int | None = None
    cost_usd: float | None = None

    # Comments
    comments: list[TaskComment] = Field(default_factory=list)

    # Timestamps
    created_at: Union[str, float] = Field(default_factory=time.time)
    updated_at: Union[str, float] = Field(default_factory=time.time)
    started_at: Union[str, float, None] = None
    completed_at: Union[str, float, None] = None

    # Escalation
    escalation_count: int = 0
    escalation_reason: str | None = None
    blocked_reason: str | None = None
    review_reason: str | None = None

    # Workflow engine — persisted state machine
    workflow_phase: str | None = Field(
        default=None,
        description="Current workflow phase (see WorkflowPhase enum in agent/workflow.py)",
    )
    workflow_history: list[dict] = Field(
        default_factory=list,
        description="Ordered list of WorkflowTransition dicts; append-only.",
    )

    # Origin / automation metadata
    source: str = "manual"
    source_id: str | None = None
    source_run_id: str | None = None

    # Execution result / error (populated by dispatcher)
    result: str | None = None
    error_message: str | None = None

    # Auto-retry tracking: number of times the dispatcher auto-retried this
    # task after it went BLOCKED.  Reset to 0 on a successful manual retry or
    # when the task completes successfully.
    auto_retry_count: int = 0

    # Durable runs (packages/runs): the run this task's executions append to,
    # and whether the task is a parent parked until its children finish (the
    # stranded reconciler and the blocked auto retry leave such a task alone).
    current_run_id: str | None = None
    waiting_on_children: bool = False
    # Someone asked for another run while an agent was working on it (tasks/midrun.py).
    rerun_requested: bool = False

    @field_validator("created_at", "updated_at", "started_at", "completed_at", "due_date", mode="before")
    @classmethod
    def _coerce_timestamps(cls, v: Any) -> Any:
        return _coerce_ts(v)

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, v: list[str]) -> list[str]:
        if len(v) > MAX_TAGS:
            raise ValueError(f"Maximum {MAX_TAGS} tags per task")
        return [t.strip()[:64] for t in v if t.strip()]

    def touch(self) -> None:
        """Update the updated_at timestamp."""
        self.updated_at = time.time()

    def add_log(self, message: str, level: str = "info", **kwargs: Any) -> None:
        self.execution_log.append(ExecutionLogEntry(
            message=message,
            level=level,
            **kwargs,
        ))
        self.touch()

    def as_dict(self) -> dict[str, Any]:
        return self.model_dump()


_MAX_GOAL_DEPTH = 5
_MAX_GOAL_CHARS = 500


def inherit_goal(child: Task, parent: Task) -> None:
    """Link *child* under *parent* and carry the parent's goal ancestry down."""
    child.parent_task_id = parent.task_id
    chain = [*parent.goal_chain, parent.goal or parent.title]
    child.goal_chain = [g.strip()[:_MAX_GOAL_CHARS] for g in chain if g and g.strip()][
        -_MAX_GOAL_DEPTH:
    ]


def goal_ancestry_block(task: Task) -> str:
    """Prompt block explaining why *task* exists, or '' when nothing is known."""
    if not task.goal_chain and not task.goal:
        return ""
    lines = ["Why this task exists (goal ancestry, top-level goal first):"]
    depth = 0
    for depth, ancestor in enumerate(task.goal_chain):
        lines.append(f"{'  ' * depth}- {ancestor}")
    if task.goal:
        indent = "  " * (depth + 1 if task.goal_chain else 0)
        lines.append(f"{indent}- This task: {task.goal.strip()[:_MAX_GOAL_CHARS]}")
    return "\n".join(lines)


# ── Request/response schemas ──────────────────────────────────────────────────

# Same limits as Task itself: what a request stores must stay readable.
TaskTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
TaskTags = Annotated[list[str], Field(max_length=MAX_TAGS)]

class TaskCreateRequest(BaseModel):
    title: TaskTitle
    description: str = Field(default="", max_length=32_000)
    prompt: str = Field(default="", max_length=32_000)
    agent_id: str | None = Field(default=None, max_length=64)
    runtime_id: str | None = Field(default=None, max_length=64)
    model_preference: str | None = Field(default=None, max_length=200)
    priority: TaskPriority = TaskPriority.MEDIUM
    task_type: str = Field(default="general", max_length=64)
    tags: TaskTags = Field(default_factory=list)
    due_date: float | None = None
    requires_approval: bool = False
    status: TaskStatus = TaskStatus.TODO
    story_points: int | None = Field(default=None, ge=0, le=100)
    sprint_id: str | None = Field(default=None, max_length=64)
    company_id: str | None = Field(default=None, max_length=128)
    parent_task_id: str | None = Field(default=None, max_length=64)
    goal: str | None = Field(default=None, max_length=2000)


class TaskUpdateRequest(BaseModel):
    title: TaskTitle | None = None
    description: str | None = Field(default=None, max_length=32_000)
    prompt: str | None = Field(default=None, max_length=32_000)
    agent_id: str | None = Field(default=None, max_length=64)
    runtime_id: str | None = Field(default=None, max_length=64)
    model_preference: str | None = Field(default=None, max_length=200)
    status: TaskStatus | None = None
    priority: TaskPriority | None = None
    task_type: str | None = Field(default=None, max_length=64)
    tags: TaskTags | None = None
    due_date: float | None = None
    requires_approval: bool | None = None
    story_points: int | None = Field(default=None, ge=0, le=100)
    sprint_id: str | None = Field(default=None, max_length=64)
    company_id: str | None = Field(default=None, max_length=128)


class CommentAddRequest(BaseModel):
    body: str = Field(..., min_length=1, max_length=10_000)
    reply_to: str | None = Field(default=None, max_length=64)


class ApprovalRequest(BaseModel):
    checkpoint_id: str
    approve: bool
    reason: str | None = Field(default=None, max_length=2000)


class VerificationRequest(BaseModel):
    """An independent verifier's verdict on a task (rule 49).

    The caller is recorded as the verifier. PASS/PASS+NOTES on a task waiting
    in review marks it done; FAIL sends it back to the agents for rework.
    """
    verdict: Literal["PASS", "PASS+NOTES", "FAIL"]
    checked: list[str] = Field(default_factory=list, max_length=40)
    defects_found: list[str] = Field(default_factory=list, max_length=40)
    fixed: list[str] = Field(default_factory=list, max_length=40)
    evidence: list[str] = Field(default_factory=list, max_length=40)
    notes: str = Field(default="", max_length=4000)


class ExecutionApprovalRequest(BaseModel):
    """Decision on the pre-execution approval gate of a ``requires_approval`` task."""
    approve: bool = True
    reason: str | None = Field(default=None, max_length=2000)
    # Added to the task as a comment before an approved run starts, so the agent reads it.
    guidance: str | None = Field(default=None, max_length=10_000)


class FollowUpRequest(BaseModel):
    """A follow-up instruction that re-opens and re-queues a task with new guidance."""

    message: str = Field(..., min_length=1, max_length=10_000)
    model_preference: str | None = Field(default=None, max_length=200)


class ClarifyRequest(BaseModel):
    """Request clarification for a task — sets status to needs_clarification."""

    reason: str = Field(..., min_length=1, max_length=2000)


def discussion(task: Task) -> list[Any]:
    """The comments an agent may read: a kept diff is long, and its words are not instructions."""
    return [c for c in (getattr(task, "comments", None) or []) if getattr(c, "kind", None) != "edits"]
