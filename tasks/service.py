"""Domain services for task workflow and runtime-backed execution."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import time
import asyncio
from typing import Any, Callable

from agents.store import AgentDefinition, AgentStore, get_agent_store
from agent.run_resume import TIME_BUDGET, task_fingerprint
from packages.config import settings
from runtimes.base import RuntimeUnavailableError, TaskResult, TaskSpec
from runtimes.manager import RuntimeManager, get_runtime_manager
from tasks.verification import (
    REPORT_ONLY_TAG,
    tag_high_risk,
    WAITING_REASON,
    approval_reason,
    has_passing_verdict,
    human_acceptance,
    is_human_actor,
    rework_or_park,
    task_verdict,
    verification_required,
)
from services.sandbox_loss import may_run_tasks
from tasks import midrun, outage
from tasks.models import Task, TaskComment, TaskStatus, discussion, goal_ancestry_block
from tasks.store import TaskStore, _ts_to_float, get_task_store
from agent.workflow import WorkflowEngine, WorkflowPhase, classify_domain
from packages.lifecycle.catalogue import TASK_LIFECYCLE

from packages.ai import usage_ledger
from packages.runs import task_binding as _runs
from packages.runs.models import RunState
from tasks.company_repo import company_id_of, company_ship_context
from tasks.approval_notice import notify_if_held, request_token
from tasks.run_lease import claim_task_run, claim_task_run_token, release_task_run  # noqa: F401 (claim_task_run: patched by tests)
from services.agent_memory import record_task_outcome, resolve_memory_key, with_agent_memory
from services.knowledge_base import with_knowledge_base

log = logging.getLogger("qwen-proxy")


class TaskRuleError(ValueError):
    """A request broke a task workflow rule; the message is safe to show users.

    ``allowed`` answers "what could I have asked for?" without changing the
    message existing clients and tests rely on.
    """

    def __init__(self, message: str, *, allowed: tuple[str, ...] | list[str] = ()) -> None:
        super().__init__(message)
        self.allowed = tuple(sorted(allowed))

    @property
    def user_message(self) -> str:
        return str(self.args[0]) if self.args else "Invalid task request"

# Self-repo task types that should ship real code (commit + PR) rather than
# stay report-only. Portfolio-materialized initiatives and GitHub-issue
# ceo_direct tasks are meant to result in shipped fixes/features. The
# default "general" task type is ALSO included so CEO-agency tasks (which
# are created as "general") produce commits/PRs instead of just reports.
# "task", "bug" and "security" are the other types of the board's "New task" form,
# and "repository_change" is a task made from a chat about the code: without them the
# finished edits were thrown away (2027-01-01).
_SELF_REPO_SHIP_CODE_TASK_TYPES = {
    "portfolio_initiative", "issue", "quick_note", "general",
    "task", "bug", "security", "repository_change",
}


def _only_evaluates(task: Task) -> bool:
    """An outside idea that nobody approved to build yet: its answer is the report.

    The prompt says to change no files. With write access agents committed the report anyway,
    and each one became a pull request nobody wanted.
    """
    from tasks.review_autopilot import BUILD, _logged, _own_idea

    return (task.source == "portfolio" and "research" in (task.tags or [])
            and _own_idea(task) and not _logged(task, BUILD))


def _ships_code(task: Task, task_type: str) -> bool:
    """Whether *task*'s edits must become a pull request: in its company's repository, else the agency's own.

    Without this, approved edits of scheduled work were dropped and the task still ended as Done.
    A report-only job changes no files, so it gets no write access.
    """
    if task_type != "scheduled":
        return task_type in _SELF_REPO_SHIP_CODE_TASK_TYPES and not _only_evaluates(task)
    return task.source == "scheduler" and REPORT_ONLY_TAG not in (task.tags or [])


async def _company_ship_context(task: Task, store: Any) -> dict[str, Any]:
    """Access to the repository of *task*'s company; empty for the agency's own work."""
    company_id = company_id_of(task)
    return await company_ship_context(company_id, store) if company_id else {}


async def _owner_may_ship_code(owner_id: str | None) -> bool:
    """Whether *owner_id*'s task may run with the platform GitHub token and auto-commit.

    Self-repo shipping pushes branches and opens PRs on the operator's repo,
    so it is limited to platform-owned work ("system...") and admins. Any
    other user's task still runs, report-only. Fails closed.
    """
    if not owner_id or owner_id.startswith("system"):
        return bool(owner_id)
    try:
        from backend.server import _doc_id_filter, get_db

        user = await get_db().users.find_one(_doc_id_filter(owner_id))
        if user is None:
            user = await get_db().users.find_one({"email": owner_id})
        return bool(user) and user.get("role") == "admin"
    except Exception as exc:  # noqa: BLE001 - unknown owner never gets repo write
        log.debug("ship-code owner lookup failed for %s: %s", owner_id, exc)
        return False


def _get_workflow_engine() -> WorkflowEngine:
    """Return a lazily-created WorkflowEngine singleton."""
    if not hasattr(_get_workflow_engine, "_instance"):
        _get_workflow_engine._instance = WorkflowEngine(get_task_store())
    return _get_workflow_engine._instance


# The lifecycle is declared once in packages/lifecycle/catalogue.py and shared
# with the generated map, the CLI and agents. This typed view is kept because
# callers already import it; deriving it removes the hand-maintained duplicate.
# WONT_DO is a resting "human declined this work" state (a rejected task must
# NOT read as failed/blocked, which imply the system tried and couldn't). It is
# reachable from any state a human can decline from and, like DONE, reopenable
# via Retry. NEEDS_CLARIFICATION is re-openable or terminable for the same
# reason: without its key, Retry on a clarified task was a 400.
ALLOWED_TRANSITIONS: dict[TaskStatus, set[TaskStatus]] = {
    TaskStatus(source): {TaskStatus(target) for target in targets}
    for source, targets in TASK_LIFECYCLE.transitions.items()
}


class TaskWorkflowService:
    """Owns lifecycle transitions, comment semantics, and approval rules."""

    def __init__(self, *, store: TaskStore | None = None) -> None:
        self.store = store or get_task_store()

    async def create_task(self, task: Task, *, actor: str) -> Task:
        if task.status is TaskStatus.DONE:
            # Creating a task as already done is the same claim as moving it there.
            task.status, task.review_reason, _ = self._verification_gate(task, actor, task.review_reason, None)
        self._validate_status_payload(task.status, blocked_reason=task.blocked_reason, review_reason=task.review_reason)
        auto_assigned_agent: AgentDefinition | None = None
        if not task.agent_id and task.status in {TaskStatus.TODO, TaskStatus.IN_PROGRESS}:
            auto_assigned_agent = await self._select_agent(task)
            if auto_assigned_agent is not None:
                task.agent_id = auto_assigned_agent.agent_id
        # Always queue for execution when the task is runnable — even when no
        # specific agent is assigned.  The coordinator will use the internal_agent
        # runtime (which routes through Nvidia NIM) as the universal fallback.
        if self.should_queue_for_execution(task.status):
            task.pending_agent_run = True
        task.add_log(
            f"Task created by {actor}",
            event_type="task_created",
            actor=actor,
            task_status=task.status,
            metadata={"source": task.source},
        )
        if auto_assigned_agent is not None:
            task.add_log(
                f"Auto-assigned to {auto_assigned_agent.name}",
                event_type="agent_auto_assigned",
                actor="system:auto-assignment",
                task_status=task.status,
                metadata={
                    "agent_id": auto_assigned_agent.agent_id,
                    "runtime_id": auto_assigned_agent.runtime_id,
                    "task_type": task.task_type,
                },
            )
        await self.store.create(task)
        return task

    @staticmethod
    def should_queue_for_execution(status: TaskStatus) -> bool:
        return status in {TaskStatus.TODO, TaskStatus.IN_PROGRESS}

    async def save(self, task: Task) -> Task:
        await self.store.update(task)
        return task

    def transition(
        self,
        task: Task,
        status: TaskStatus,
        *,
        actor: str,
        blocked_reason: str | None = None,
        review_reason: str | None = None,
        message: str | None = None,
        pending_agent_run: bool | None = None,
    ) -> Task:
        if status != task.status and not TASK_LIFECYCLE.can(task.status.value, status.value):
            raise TaskRuleError(
                f"Cannot transition task from {task.status.value} to {status.value}",
                allowed=TASK_LIFECYCLE.allowed(task.status.value),
            )

        if status is TaskStatus.DONE:
            status, review_reason, message = self._verification_gate(task, actor, review_reason, message)

        self._validate_status_payload(status, blocked_reason=blocked_reason, review_reason=review_reason)

        if status in {TaskStatus.TODO, TaskStatus.IN_PROGRESS} and task.status not in {TaskStatus.TODO, TaskStatus.IN_PROGRESS}:
            self._retire_verdict(task, actor)
            if task.status is TaskStatus.WONT_DO:
                # Closing asked this run to stop; the reopened work gets a run of its own.
                task.current_run_id = None
        task.status = status
        task.blocked_reason = blocked_reason if status is TaskStatus.BLOCKED else None
        task.review_reason = review_reason if status is TaskStatus.IN_REVIEW else None

        if status in {TaskStatus.TODO, TaskStatus.IN_PROGRESS}:
            # Both states are "runnable" — the dispatcher's list_pending() requires
            # status in {todo, in_progress} AND pending_agent_run is True. Previously
            # TODO was not handled here, so a FAILED→TODO retry left pending_agent_run
            # False and the dispatcher never picked the task back up.
            if status is TaskStatus.IN_PROGRESS and task.started_at is None:
                task.started_at = time.time()
            task.pending_agent_run = True if pending_agent_run is None else pending_agent_run
        elif status in {TaskStatus.IN_REVIEW, TaskStatus.BLOCKED, TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.WONT_DO}:
            task.pending_agent_run = bool(pending_agent_run) if pending_agent_run is not None else False

        if status in {TaskStatus.DONE, TaskStatus.WONT_DO} and task.completed_at is None:
            task.completed_at = time.time()
        if status in {TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.BLOCKED, TaskStatus.IN_REVIEW, TaskStatus.FAILED}:
            if status is not TaskStatus.DONE:
                task.completed_at = None

        task.add_log(
            message or f"Task moved to {status.value} by {actor}",
            event_type="status_changed",
            actor=actor,
            task_status=status,
            metadata={
                "blocked_reason": blocked_reason,
                "review_reason": review_reason,
            },
        )
        return task

    @staticmethod
    def _retire_verdict(task: Task, actor: str) -> None:
        """Re-opened work needs a fresh verdict: a PASS on the old result must not
        complete the new one (rule 49). The retired report stays in the log."""
        old = task.verification
        if old is None:
            return
        task.add_log(
            f"Previous verification ({old.verdict} by {old.verifier}) retired: the work was re-opened by {actor}",
            event_type="verification_retired",
            actor=actor,
            task_status=task.status,
            metadata={"verification": old.model_dump(mode="json")},
        )
        task.verification = None

    @staticmethod
    def _verification_gate(
        task: Task, actor: str, review_reason: str | None, message: str | None
    ) -> tuple[TaskStatus, str | None, str | None]:
        """Rule 49: decide where a request to mark ``task`` DONE actually lands.

        A person moving it to done is the independent verifier and is recorded
        as such. Anyone else needs a PASS already on the task; a FAIL sends the
        work back for rework, and no verdict parks it in review.
        """
        if not verification_required():
            return TaskStatus.DONE, review_reason, message
        if is_human_actor(actor) and not has_passing_verdict(task):
            task.verification = human_acceptance(actor)
        verdict = task.verification
        if verdict is not None and verdict.passed:
            return TaskStatus.DONE, review_reason, message
        if verdict is not None:  # FAIL: rework, or a person after repeated failures
            return rework_or_park(task, actor)
        return TaskStatus.IN_REVIEW, WAITING_REASON, f"Not marked done by {actor}: {WAITING_REASON}"

    def assign_agent(self, task: Task, agent_id: str | None, *, actor: str) -> Task:
        previous = task.agent_id
        task.agent_id = agent_id
        if agent_id and self.should_queue_for_execution(task.status):
            midrun.arm_run(task)
        task.add_log(
            f"Agent assignment updated by {actor}",
            event_type="agent_assigned",
            actor=actor,
            task_status=task.status,
            metadata={"previous_agent_id": previous, "agent_id": agent_id},
        )
        return task

    def add_comment(
        self,
        task: Task,
        *,
        author: str,
        body: str,
        reply_to: str | None = None,
        kind: str | None = None,
    ) -> TaskComment:
        if reply_to and not any(comment.comment_id == reply_to for comment in task.comments):
            raise TaskRuleError(f"Unknown parent comment: {reply_to}")

        comment = TaskComment(author=author, body=body, reply_to=reply_to, kind=kind)
        task.comments.append(comment)
        task.add_log(
            f"Comment added by {author}",
            event_type="comment_added",
            actor=author,
            task_status=task.status,
            metadata={"comment_id": comment.comment_id, "reply_to": reply_to},
        )

        is_agent = author.startswith("agent:")
        if not is_agent and task.status is TaskStatus.IN_REVIEW:
            self.transition(
                task,
                TaskStatus.IN_PROGRESS,
                actor=author,
                message=f"Task re-entered execution after comment by {author}",
                pending_agent_run=True,
            )

        return comment

    def record_approval(
        self,
        task: Task,
        *,
        checkpoint_id: str,
        approved: bool,
        actor: str,
        reason: str | None = None,
    ) -> Task:
        checkpoint = next(
            (item for item in task.approval_checkpoints if item.checkpoint_id == checkpoint_id),
            None,
        )
        if checkpoint is None:
            raise TaskRuleError(f"Unknown checkpoint: {checkpoint_id}")

        checkpoint.approved = approved
        checkpoint.approved_by = actor
        checkpoint.approved_at = time.time()
        checkpoint.reason = reason

        if approved:
            pending_required = [
                item for item in task.approval_checkpoints
                if item.required and item.approved is not True
            ]
            if not pending_required:
                self.transition(
                    task,
                    TaskStatus.DONE,
                    actor=actor,
                    message=f"All approvals completed by {actor}",
                )
        else:
            self.transition(
                task,
                TaskStatus.IN_PROGRESS,
                actor=actor,
                message=f"Checkpoint rejected by {actor}; task returned to execution",
                pending_agent_run=True,
            )

        task.add_log(
            f"Checkpoint {'approved' if approved else 'rejected'} by {actor}",
            event_type="approval_decision",
            actor=actor,
            task_status=task.status,
            metadata={"checkpoint_id": checkpoint_id, "approved": approved, "reason": reason},
        )
        return task

    def approve_execution(
        self, task: Task, *, actor: str, approved: bool = True, reason: str | None = None
    ) -> Task:
        """Record the human decision on a task's **pre-execution** approval gate.

        A ``requires_approval`` task is parked by the dispatcher before it runs
        (charter Gate Matrix). Approve → set ``execution_approved`` and re-queue
        for execution; reject → WONT_DO (a human declined the work — terminal but
        reopenable via Retry). Rejection deliberately does NOT go to BLOCKED or
        FAILED: those mean the system tried and couldn't, and would be swept by
        the auto-retry reconciler and the blocked-backlog retirement, so a
        declined task would churn or be mislabelled as a failure. This gate stops
        risky/outward-facing work from running unattended; it is distinct from
        ``record_approval`` (which signs off COMPLETED work).
        """
        if approved:
            task.execution_approved = True
            self.transition(
                task,
                TaskStatus.IN_PROGRESS,
                actor=actor,
                message=f"Execution approved by {actor}",
                pending_agent_run=True,
            )
        else:
            task.execution_approved = False
            self.transition(
                task,
                TaskStatus.WONT_DO,
                actor=actor,
                message=f"Execution rejected by {actor}: {reason or 'no reason given'}",
            )
        task.add_log(
            f"Pre-execution gate {'approved' if approved else 'rejected'} by {actor}",
            event_type="approval_decision",
            actor=actor,
            task_status=task.status,
            metadata={"gate": "pre_execution", "approved": approved, "reason": reason},
        )
        return task

    def retry(self, task: Task, *, actor: str, reset_auto_retry: bool = True) -> Task:
        """Re-run a task. Permissive across every non-active state so the dashboard
        Retry button (which is always visible) never returns a 400: terminal,
        blocked, in-review and clarification-pending tasks are re-opened, while
        already-runnable tasks (todo/in_progress) are simply re-armed.

        ``reset_auto_retry`` clears the dispatcher's auto-retry budget (the
        ``auto_retry_count`` cap and the runtime-unavailable event count). It
        MUST stay True for a human-initiated retry — a person acting on a task
        is a fresh start. The dispatcher's own ``_auto_retry_blocked`` loop
        passes it False: if auto-retry reset its own budget, the cap of 5 would
        never be reached (the count resets to 0 then increments to 1 every
        cycle) and a task that deterministically times out would be re-queued
        forever, which is exactly what happened to poison portfolio tasks.
        """
        if task.status in {TaskStatus.TODO, TaskStatus.IN_PROGRESS}:
            # Already runnable — re-arm the agent run without an illegal self-transition.
            midrun.arm_run(task)
            task.add_log(
                f"Task re-armed for retry by {actor}",
                event_type="status_changed",
                actor=actor,
                task_status=task.status,
            )
        else:
            # FAILED → TODO (back of the queue); everything else → IN_PROGRESS (resume).
            target = TaskStatus.TODO if task.status is TaskStatus.FAILED else TaskStatus.IN_PROGRESS
            self.transition(
                task,
                target,
                actor=actor,
                message=f"Task reset for retry by {actor}",
                pending_agent_run=True,
            )
        clear_retry_deferral(task)
        if reset_auto_retry:
            task.auto_retry_count = 0  # human retry resets the auto-retry counter
            task.add_log(
                "Runtime-unavailable counter reset by human retry",
                event_type="runtime_retry_reset",
                actor=actor,
                task_status=task.status,
            )
        task.error_message = None
        return task

    def follow_up(
        self,
        task: Task,
        *,
        actor: str,
        message: str,
        model_preference: str | None = None,
    ) -> Task:
        """Add a follow-up instruction to a task and re-queue it for execution.

        Unlike :meth:`retry` (which simply re-runs the same task), ``follow_up``
        lets a human (or the CEO) give *new* guidance. The message is appended as a
        comment so it carries into the agent's conversation/instruction context
        (see ``_build_spec``'s ``conversation`` key), then the task is re-opened and
        re-queued. Works from any non-active state (done/failed/blocked/in_review)
        and from in_progress (which just re-arms the pending run).
        """
        if not message or not message.strip():
            raise TaskRuleError("Follow-up message must not be empty")

        # Append the new instruction as a comment first — this becomes part of the
        # conversation history handed to the runtime on the next run.
        self.add_comment(task, author=actor, body=message)

        if model_preference:
            task.model_preference = model_preference

        # add_comment already re-queues IN_REVIEW tasks for non-agent authors; for
        # other states, re-open and queue explicitly.
        if not task.pending_agent_run:
            if task.status is TaskStatus.IN_PROGRESS:
                midrun.arm_run(task)
            else:
                self.transition(
                    task,
                    TaskStatus.IN_PROGRESS,
                    actor=actor,
                    message=f"Follow-up requested by {actor}",
                    pending_agent_run=True,
                )
        clear_retry_deferral(task)
        task.add_log(
            "Runtime-unavailable counter reset by follow-up",
            event_type="runtime_retry_reset",
            actor=actor,
            task_status=task.status,
        )
        task.error_message = None
        return task

    def escalate(self, task: Task, *, actor: str, reason: str | None = None) -> Task:
        task.escalation_count += 1
        task.escalation_reason = reason or task.escalation_reason
        self.transition(
            task,
            TaskStatus.BLOCKED,
            actor=actor,
            blocked_reason=reason or "Escalated for human intervention",
            message=f"Task escalated by {actor}",
        )
        return task

    def _validate_status_payload(
        self,
        status: TaskStatus,
        *,
        blocked_reason: str | None,
        review_reason: str | None,
    ) -> None:
        if status is TaskStatus.BLOCKED and not blocked_reason:
            raise TaskRuleError("blocked_reason is required when moving a task to blocked")
        if status is TaskStatus.IN_REVIEW and not review_reason:
            raise TaskRuleError("review_reason is required when moving a task to in_review")

    async def _select_agent(self, task: Task) -> AgentDefinition | None:
        agent_store = get_agent_store()
        runtime_manager = get_runtime_manager()
        candidates = await agent_store.list_for_user(task.owner_id, include_public=True)

        # ── Company specialist routing ──────────────────────────────────
        # If a task carries a "company:{id}" tag, prefer agents that belong
        # to that company (registered by CompanyAgencyService.activate_company).
        # This is the bridge that makes provisioned specialists actually
        # receive dispatched work instead of being orphaned database records.
        task_company_id: str | None = None
        for tag in (task.tags or []):
            if tag.startswith("company:") and len(tag) > 8:
                task_company_id = tag[8:]
                break
        if task_company_id and candidates:
            company_candidates = [
                a for a in candidates
                if a.owner_id == task_company_id
                or any(t == f"company:{task_company_id}" for t in (a.tags or []))
            ]
            if company_candidates:
                candidates = company_candidates

        # Also match on specialist-family tags if the task carries one.
        task_specialist_family: str | None = None
        for tag in (task.tags or []):
            if tag.startswith("specialist-family:") and len(tag) > 18:
                task_specialist_family = tag[18:]
                break
        if task_specialist_family and candidates:
            family_candidates = [
                a for a in candidates
                if a.role == task_specialist_family
                or any(t == f"specialist-family:{task_specialist_family}" for t in (a.tags or []))
            ]
            if family_candidates:
                candidates = family_candidates

        if not candidates:
            return None
        open_counts = await self.store.count_by_agent(
            owner_id=task.owner_id,
            statuses={
                TaskStatus.TODO,
                TaskStatus.IN_PROGRESS,
                TaskStatus.IN_REVIEW,
                TaskStatus.BLOCKED,
            },
        )
        active_counts = await self.store.count_by_agent(
            owner_id=task.owner_id,
            statuses={TaskStatus.IN_PROGRESS},
        )

        def _score(agent: AgentDefinition) -> tuple[int, int, float]:
            score = 0
            task_types = {task_type.strip().lower() for task_type in (agent.task_types or []) if task_type}
            task_type = (task.task_type or "general").strip().lower()

            if task_type and task_type in task_types:
                score += 100
            elif "general" in task_types:
                score += 45
            elif not task_types:
                score += 20

            if task.runtime_id and agent.runtime_id == task.runtime_id:
                score += 30
            elif not task.runtime_id and agent.runtime_id:
                runtime = runtime_manager.get_runtime(agent.runtime_id)
                if runtime and runtime.get("health", {}).get("available") is True:
                    score += 15

            if task.model_preference and agent.model == task.model_preference:
                score += 10

            if agent.is_public:
                score += 5

            if any(tag.startswith("crispy:") for tag in agent.tags):
                score += 3

            score -= open_counts.get(agent.agent_id, 0) * 12
            score -= active_counts.get(agent.agent_id, 0) * 25

            return (score, -agent.use_count, -agent.created_at)

        ranked = sorted(candidates, key=_score, reverse=True)
        best = ranked[0]
        best_score = _score(best)[0]
        if best_score <= 0:
            return None
        return best


# PR #937: lowered from 10 to 5. With the self_heal module unblocking tasks
# every minute, 10 retries meant a task could burn 10 dispatch cycles before
# getting blocked — each cycle hitting a dead endpoint. 5 is enough to ride
# out a transient blip, and the self_heal pass will unblock it after the
# brain failovers anyway.
_DISPATCH_RETRY_LIMIT = 5  # max re-queues before a task is blocked
# Re-queues wait this long (doubling per attempt) so the five attempts span the
# outage that caused them. Immediate re-queues burned all five, and five
# workspace uploads, inside one LLM brownout.
_RETRY_BACKOFF_BASE_S = 120.0
_RETRY_BACKOFF_MAX_S = 1800.0


def clear_retry_deferral(task: Task) -> None:
    """A human retry or follow-up runs now, not after a stale backoff."""
    task.retry_not_before = None


def retry_backoff_s(attempt: int) -> float:
    """Seconds to wait before re-queue number *attempt* (0-based) runs."""
    return min(_RETRY_BACKOFF_BASE_S * (2 ** max(attempt, 0)), _RETRY_BACKOFF_MAX_S)
_BRAIN_DEFER_LIMIT = 12     # max brain-unavailable deferrals before blocking — a
                            # missing brain is an operator-fixable config issue, so
                            # we keep the task queued a little longer than a runtime
                            # outage before parking it as BLOCKED.

# Outward-facing gate (charter Gate Matrix). These are the task_types and tags
# whose work leaves the repo *without* passing through a human merge: deploys,
# releases, external writes, irreversible operations. The dispatcher promotes
# them to requires_approval before the first run when AGENCY_GATE_OUTWARD_FACING
# is on.
#
# Work that only commits to an agent branch and opens a PR (bug_fix, feature,
# refactor, issue intake, quick notes, …) is deliberately NOT here: agents can
# neither push to a protected branch nor merge (agent/autonomy_gate.py), so the
# human merge is already the gate. Parking that work *before* it runs as well
# made the operator approve every fix twice and stalled the agency whenever they
# were away — the charter puts bug fixes in the autonomous lane.
_OUTWARD_FACING_TASK_TYPES = frozenset({"release", "deploy", "runtime_change"})
_OUTWARD_FACING_TAGS = frozenset({"external-write", "deploy", "release", "irreversible"})


def _gate_outward_facing_enabled() -> bool:
    """Whether outward-facing autonomous tasks are auto-promoted to requires_approval.

    Read at call time so it is tunable without a restart. Default on — the human
    who wired the Telegram gate wants the prompt; flip to false for hands-off
    autonomy where only the merge alert matters.
    """
    return os.environ.get("AGENCY_GATE_OUTWARD_FACING", "true").strip().lower() in (
        "true", "1", "yes", "on",
    )


def _is_outward_facing(task: Task) -> bool:
    """True when a task's work leaves the repo (commits/PR, deploy, release, …).

    Total and side-effect-free: an unknown task_type with no matching tag is
    treated as internal, so a misclassification can only ever *fail open to
    autonomy* (run without a prompt), never silently gate everything.
    """
    if (task.task_type or "").strip().lower() in _OUTWARD_FACING_TASK_TYPES:
        return True
    for tag in (task.tags or []):
        t = str(tag).strip().lower()
        if t in _OUTWARD_FACING_TAGS or t.startswith("risk:"):
            return True
    return False


# Hard limits (operator decision, 2026-11-07): even in full autonomy, work that
# spends money, touches secrets or access, or deletes data waits for a human.
# These are gated whatever AGENCY_GATE_OUTWARD_FACING says.
_HARD_LIMIT_TAGS = frozenset({
    "irreversible", "risk:spend", "risk:secrets", "risk:delete", "spend", "billing",
    "secrets", "credentials", "delete", "data-deletion",
})
# Errs toward holding: a false positive costs one human approval, a false
# negative lets the agency spend, grant access or delete on its own.
_HARD_LIMIT_RE = re.compile(
    r"\b(?:delete|drop|purge|wipe|truncate|destroy|remove|reset|rm\s+-rf|erase|clear)\b"
    r"\W+(?:\w+\W+){0,3}?"
    r"(?:database|db|collection|table|records|data|compan(?:y|ies)|users?|backups?|"
    r"repo(?:sitory)?|branch(?:es)?|bucket|service|files?|folders?|uploads?|logs?|"
    r"volumes?|disk|accounts?|history)\b"
    r"|\b(?:secret|secrets|credential|credentials|api[ _-]?keys?|password|passwords|rbac|"
    r"gh_pat|tokens?\W+(?:\w+\W+){0,2}?(?:env|render|vault)|"
    r"(?:grant|give|add|assign)\W+(?:\w+\W+){0,2}?(?:admin|owner|role|permissions?|access)|"
    r"(?:rotate|revoke)\W+(?:\w+\W+){0,2}?(?:keys?|tokens?|access|secrets?))\b",
    re.IGNORECASE,
)


# ── What counts as spending the operator's money ──
# What a person wrote and what the task asks for counts in full. An agent's report counts too, except
# when customers are the ones who buy ("customers can pay again") and for a few exact sentences.
_AGENT_ID = re.compile(r"specialist:[0-9a-f]+|agent_[0-9a-f]+")  # as agents sign their comments
_SPEND_TAGS = frozenset({"risk:spend", "spend", "billing"})
_SPEND_RE = re.compile(
    r"\b(?:pay(?:s|ing)?(?!\W+(?:\w+\W+)?attention\b)(?!\W+(?:off|down|back)\W+(?:\w+\W+){0,3}?debt\b)|"
    r"purchas(?:e|es|ing)|buy(?:s|ing)?|subscrib(?:e|es|ing)(?!\W+to\W+(?:\w+\W+){0,2}?(?:events?|topics?|channels?|queues?|webhooks?|streams?)\b)|top(?:ping)?\W+up|"
    r"(?:spend|order|invest|donate|transfer|send|charge|bid|book)\b[^.\n]{0,40}?"
    r"(?:[$€£]\s?\d+|\d\s?(?:usd|eur|gbp|dollars|euros|pounds))|"
    r"spend\W+(?:\w+\W+){0,2}?money|"
    r"(?:run|launch|start|boost)\W+(?:\w+\W+){0,3}?(?:ads(?!\.txt)|ad\W+campaigns?)|"
    r"sign(?:ing)?\W+up\W+(?:\w+\W+){0,4}?(?:pro|premium|paid|business|enterprise)\W+(?:plan|tier|account)|"
    r"order(?:ing)?\W+(?:\w+\W+){0,3}?(?:licen[cs]es?|seats?|domains?(?!\W+(?:tables?|list|names?\W+by|by))|hardware|laptops?|computers?|servers?)|"
    r"(?:renew|register)\W+(?:\w+\W+){0,3}?domains?(?!\W+(?:models?|events?|class(?:es)?|objects?|services?|handlers?|routes?|types?))|"
    r"charge\W+(?:\w+\W+){0,3}?card|"
    r"hire\W+(?:\w+\W+){0,2}?(?:freelancers?|contractors?|agency|writers?|designers?|developers?)|"
    r"allow_paid_brain\W+(?:to\W+)?(?:true|on|1)|"
    r"(?:enable|(?:turn|switch)\W+on)\W+allow_paid_brain|"
    r"(?:set|switch|change|use)\W+(?:\w+\W+){0,4}?explicit_paid|"
    r"(?:change|update|add|set up|enable)\W+(?:\w+\W+){0,2}?(?:billing|payment)\W+(?:plan|method|account|details|card)|"
    r"(?:cancel|start|renew)\W+(?:\w+\W+){0,2}?subscription|"
    r"(?:add|buy|top up)\W+(?:\w+\W+){0,2}?credits?|"
    r"(?:increase|raise|set|double)\W+"
    r"(?!(?:\w+\W+){0,2}?(?:performance|token|time|error|latency|size|step|retry)\W+budget)"
    r"(?:\w+\W+){0,2}?(?:budget|spend|spending)|"
    r"upgrade\W+(?:\w+\W+){0,4}?(?:plan|tier)|"
    r"paid\W+(?:\w+\W+){0,1}?(?:plan|tier|models?|providers?|access|subscription)|top up|"
    r"provision\W+(?:\w+\W+){0,2}?(?:gpu|server|instance|database|db))\b",
    re.IGNORECASE,
)

# Right before a purchase: customers are the ones who buy. Any other words in between count as a proposal
# ("customers asked, so buy ...").
_CUSTOMERS_BUY = re.compile(
    r"(?<!\bto )(?<!\bfor )(?<!\bask )(?<!\btell )(?<!\bget )"
    r"\b(?:customers?|visitors?|buyers?|shoppers?|guests?|users|clients|subscribers) "
    r"(?:(?:who|that) )?(?:(?:now|again|also|still) )?"
    r"(?:can|could|may|might|cannot|can't|(?:are|were|(?:will|would) be) able to) (?:(?:now|again|also|still|once) )?$",
    re.IGNORECASE)
_FOR_US = re.compile(
    r"\b(?:for us|we need|our behalf|(?<!\bpay )(?:the|our) agency(?! (?:web)?(?:page|site|app|dashboard)\b))\b",
    re.IGNORECASE)  # customers who "pay the agency" spend their own money
_ITS_OBJECT = re.compile(r"\w+ (?:(?:to|for|with) )?(?:the|a|an|our) ", re.IGNORECASE)  # "subscribe to the [paid plan]"
# Whole sentences that can mean nothing else: what a page shows, and a tool that was turned down.
_HARMLESS = re.compile(
    r"[\W_]*(?:(?:(?:i|we) )?(?:tested|checked|verified) that (?:the|our) (?:[a-z]{1,20} )?(?:page|screen|dialog|button|menu) "
    r"(?:shows|displays|lists) (?:the|a|our)|not useful[*_]*: [*_]*(?:it|this|the tool|the service) "
    r"(?:only )?(?:needs|requires|works with) (?:the|a|its)) paid (?:plan|version|tier|account)s?[\W_]*", re.IGNORECASE)
_FILE_NAME = re.compile(r"\b[\w/-]{1,200}\.(?:py|jsx?|tsx?|md|html|css|json|ya?ml)\b")
_CHANGED = re.compile(
    r"\b(?:changed?|updated?|fixed|edited|added|created|renamed|removed|deleted|"
    r"moved|modified|refactored|tested|reviewed|wrote|read|see)\b",
    re.IGNORECASE)
_STARTS = re.compile(
    r"\b(?:re-?)?(?:runs?|ran|running|execut(?:es?|ed|ing)|calls?|calling|starts?|started|starting|"
    r"launch(?:es|ed|ing)?|us(?:es?|ed|ing)|"
    r"invok(?:es?|ed|ing)|trigger(?:s|ed|ing)?|try|tried|kick(?:s|ed|ing)?|schedul(?:es?|ed|ing)|"
    r"python3?|node|bash|sh)\b", re.IGNORECASE)
_WITH_ARGUMENTS = re.compile(_FILE_NAME.pattern + r"[`'\"]{0,2}\s{1,3}-")  # "add-credits.py --amount 200"
_EDITED_TO_USE = re.compile(  # "Changed add-credits.py to use the new API": nothing is run
    r"\b(?:changed|updated|edited|modified|refactored|fixed) [`'\"]?"
    + _FILE_NAME.pattern + r"[`'\"]? to use (?=(?:the|an?) )",
    re.IGNORECASE)
_SENTENCE = re.compile(r"(?<=[.!?;])\s+|\n")


def _sentence_proposes(sentence: str) -> bool:
    if _HARMLESS.fullmatch(sentence[:300]) and len(sentence) <= 300:
        return False
    found = _SPEND_RE.search(sentence)
    if found and _FOR_US.search(sentence):
        return True
    harmless = None  # where the last purchase began that is only described
    while found:
        before = sentence[:found.start()]
        described = (_CUSTOMERS_BUY.search(before[-120:])
                     or (harmless is not None and _ITS_OBJECT.fullmatch(before[harmless:])))
        if not described:
            return True
        harmless = found.start()
        found = _SPEND_RE.search(sentence, harmless + 1)  # one match can hide the next
    return False


def _names_a_purchase(text: str) -> bool:
    """A sentence that only says that buy.js was changed is no purchase; running or just naming it may be."""
    before = ""
    for sentence in _SENTENCE.split(text):
        if _FILE_NAME.search(sentence) and _sentence_proposes(sentence):
            one_file = len(_FILE_NAME.findall(sentence)) == 1  # not "changed a.md to use the script buy.py"
            said = _EDITED_TO_USE.sub("changed file ", sentence) if one_file else sentence
            told_to_run = (_STARTS.search(f"{before[-20:]} {said}")  # "Run\nscripts/add-credits.py"
                           or _WITH_ARGUMENTS.search(sentence))
            if told_to_run or not _CHANGED.search(sentence):
                return True
        before = sentence or before
    return False


def _proposes(text: str) -> bool:
    """Whether an agent's report may propose to spend money. In doubt it does: then a person is asked."""
    # Without the names first: the dot in "order the hosting from hosting.md for $50" hides the amount.
    plain = _FILE_NAME.sub("file", text)
    if _SPEND_RE.search(plain) and any(_sentence_proposes(part) for part in _SENTENCE.split(plain)):
        return True
    return plain != text and bool(_SPEND_RE.search(text)) and _names_a_purchase(text)


_remembered: dict[bytes, bool] = {}  # digest of a question and a text → the answer


def _ask(question: str, text: str, answer: Callable[[str], object]) -> bool:
    """Remembered, because lists ask for every task again and a long text takes some milliseconds."""
    key = hashlib.sha256(f"{question}:{text}".encode("utf-8", "replace")).digest()
    found = _remembered.get(key)
    if found is None:
        if len(_remembered) >= 20_000:
            _remembered.clear()
        found = _remembered[key] = bool(answer(text))
    return found


def by_a_person(author: str | None, task: Task) -> bool:
    """Whether a person wrote this. Agents sign with their bare id, which ``is_human_actor`` takes for a person."""
    return is_human_actor(author) and author != task.agent_id and not _AGENT_ID.fullmatch(author or "")


def _asked_to_spend(task: Task) -> bool:
    """Whether the task itself, or a person's comment on it, mentions spending."""
    own = [task.title, task.description, task.prompt,
           *(c.body for c in discussion(task) if by_a_person(c.author, task))]
    return _has_tag(task, _SPEND_TAGS) or _ask("mentions", "\n".join(str(t) for t in own if t), _SPEND_RE.search)


def _is_spending(task: Task) -> bool:
    """True when a task may spend the operator's money."""
    return _asked_to_spend(task) or any(
        _ask("proposes", str(c.body or ""), _proposes)
        for c in discussion(task) if not by_a_person(c.author, task))


def _declined_since_approval(task: Task) -> bool:
    """Whether the reviewer declined to approve *task* and no approval decision came after that."""
    from tasks.review_autopilot import DECLINED

    last = next((e.event_type for e in reversed(task.execution_log)
                 if e.event_type in (DECLINED, "approval_decision")), None)
    return last == DECLINED


def why_a_person_is_asked(task: Task) -> str:
    """The reason shown on a task that waits for approval, in plain words."""
    if _asked_to_spend(task):
        return "⏸ This may spend money, so you decide whether it starts."
    if _declined_since_approval(task):
        also = " and a comment mentions spending" if _is_spending(task) else ""
        return f"⏸ The reviewer did not approve this{also}, so you decide whether it starts."
    if _is_spending(task):
        return "⏸ An agent's report mentions spending, so you decide whether it starts."
    if _is_hard_limit(task) or _is_outward_facing(task):
        return "⏸ This is too risky to start without your OK."
    return "⏸ This task is set to ask you before it starts."


def _told_to_the_runtime(task: Task) -> str:
    # Everything the runtime can be told: title, description, prompt, and every
    # comment (_compose_instruction sends the last 10, _build_spec the last 20
    # as conversation history). Never truncated.
    comments = [str(getattr(c, "body", "") or "") for c in discussion(task)]
    return "\n".join(filter(None, (task.title, task.description, task.prompt, *comments)))


def _has_tag(task: Task, tags: frozenset[str]) -> bool:
    return any(str(tag).strip().lower() in tags for tag in (task.tags or []))


_NOT_STARTED = "runtime_not_started"  # log entry: no runtime was given the task in this run


def _may_have_spent(task: Task) -> bool:
    """True when a task that may spend money has run since it was last approved.

    Rework, the automatic retries and a restart all start another run, which could pay a second time.
    It could also make a purchase that an agent proposed after the approval was given.
    """
    began = False
    for entry in reversed(task.execution_log):
        if entry.event_type == "approval_decision" and (entry.metadata or {}).get("gate") == "pre_execution":
            break
        if entry.event_type == _NOT_STARTED and not began:
            return False
        began = began or entry.event_type == "execution_context"
    return began and _is_spending(task)


def _is_hard_limit(task: Task) -> bool:
    """True when a task spends money, touches secrets or access, or deletes data."""
    return (_has_tag(task, _HARD_LIMIT_TAGS) or _is_spending(task)
            or bool(_HARD_LIMIT_RE.search(_told_to_the_runtime(task))))


def only_a_person_may_approve(task: Task) -> bool:
    """Spending always; other hard limits and outward-facing work while full autonomy is off (operator, 2026-12-31)."""
    from tasks.independent_verifier import full_autonomy

    return _is_spending(task) or ((_is_hard_limit(task) or _is_outward_facing(task)) and not full_autonomy())


def reviewer_decides(task: Task) -> bool:
    """True when the review autopilot decides about *task*, so a person is not asked."""
    from tasks.independent_verifier import full_autonomy
    from tasks.review_autopilot import DECLINED, HELD, enabled

    return (enabled() and full_autonomy() and not only_a_person_may_approve(task)
            and not any(e.event_type in (DECLINED, HELD) for e in task.execution_log))


def _approved_automatically(task: Task) -> bool:
    """True when the latest approval to run came from the agency itself, not from a person."""
    for entry in reversed(task.execution_log):
        if entry.event_type == "approval_decision" and (entry.metadata or {}).get("gate") == "pre_execution":
            return str(entry.actor or "").startswith(("agent:", "system:"))
    return False


def _must_ask(task: Task) -> bool:
    """True when the pre-execution gate would hold *task* until it is approved."""
    approved = task.execution_approved and not (_approved_automatically(task) and only_a_person_may_approve(task))
    return not approved and (task.requires_approval or _is_hard_limit(task)
                             or (_gate_outward_facing_enabled() and _is_outward_facing(task)))


async def _brain_is_configured() -> bool:
    """Best-effort, fail-open check that *some* usable LLM brain is configured.

    Returns ``True`` unless we can positively determine that NO brain is reachable
    (no ``AGENT_LLM_BASE_URL`` override, no explicit ``OLLAMA_BASE``, no free NVIDIA
    key, paid brain not allowed, and no configured provider record with a usable
    endpoint). Used as a pre-dispatch gate so a misconfigured deploy *defers* tasks
    (keeps them queued) instead of spinning up a worktree per task and hammering a
    dead endpoint. Never raises — any probe error fails open (assume configured) so
    this can never wedge the happy path or a non-standard provider setup.
    """
    try:
        if os.environ.get("AGENT_LLM_BASE_URL", "").strip():
            return True
        if os.environ.get("OLLAMA_BASE", "").strip():
            # Operator explicitly pointed at a local/remote Ollama — trust intent.
            return True
        try:
            import packages.ai.brain as brain_policy
            if brain_policy.resolve_free_nvidia_brain() is not None:
                return True
            if brain_policy.allow_paid_brain():
                return True
        except Exception:
            return True  # fail-open
        # Any configured provider record with a usable endpoint (incl. ollama)?
        try:
            from backend.server import _list_configured_provider_records
            for rec in await _list_configured_provider_records():
                rtype = str(rec.get("type") or "").lower()
                base = str(rec.get("base_url") or "").strip()
                key = str(rec.get("api_key") or "").strip()
                if base and (rtype == "ollama" or key):
                    return True
        except Exception:
            return True  # fail-open — never block dispatch on a registry probe error
        return False
    except Exception:  # pragma: no cover - defensive belt-and-braces
        return True


def _is_brain_connection_error(exc: BaseException) -> bool:
    """True if *exc* looks like an LLM-brain/endpoint connectivity failure.

    Such errors are transient/operator-fixable (the brain is unreachable), not a
    task defect, so they should re-queue like ``RuntimeUnavailableError`` rather
    than mark the task permanently FAILED. Matches httpx connection/timeout types
    and common connection-refused message fragments (the error usually arrives
    wrapped in several layers, so we also sniff the stringified message)."""
    try:
        import httpx
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout,
                            httpx.ReadTimeout, httpx.PoolTimeout)):
            return True
    except Exception:  # pragma: no cover - httpx always present in this app
        pass
    s = str(exc).lower()
    return any(k in s for k in (
        "connection refused", "connecterror", "failed to connect",
        "all connection attempts failed", "name or service not known",
        "max retries", "no brain", "connection error",
    ))


_TRANSIENT_CLIENT_STATUSES = frozenset({408, 425, 429})


def _is_transient_status(status: int) -> bool:
    """429-class client statuses and every 5xx (529 overloaded included) are retryable."""
    return status in _TRANSIENT_CLIENT_STATUSES or 500 <= status <= 599


_TRANSIENT_MARKERS = (
    "rate limit", "rate-limit", "too many requests",
    "overloaded", "service unavailable", "bad gateway", "gateway timeout",
    "temporarily unavailable", "sandbox provider",
)
# A bare "429" also matches ids and ports ("task 4290", "port 8429"), so require
# it to stand alone as a status code.
_TRANSIENT_STATUS_RE = re.compile(r"(?<![\w.])429(?![\w.])")


def _is_transient_error(exc: BaseException) -> bool:
    """True if *exc* is a retryable provider/sandbox failure, not a task defect.

    Covers brain connectivity errors plus rate limits, upstream 5xx and sandbox
    API errors (``status`` attribute on the exception, e.g. FreestyleApiError or
    httpx.HTTPStatusError). Re-queueing stays capped by ``_DISPATCH_RETRY_LIMIT``,
    so a persistent outage still ends in BLOCKED rather than looping forever.
    """
    status = getattr(exc, "status", None)
    if status is None:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        # A real HTTP status is authoritative and is checked first: wording in
        # the message ("connection refused", "rate limit") must not turn a 400
        # into a retry.
        return _is_transient_status(status)
    if _is_brain_connection_error(exc):
        return True
    s = str(exc).lower()
    return any(marker in s for marker in _TRANSIENT_MARKERS) or bool(_TRANSIENT_STATUS_RE.search(s))


class TaskExecutionCoordinator:
    """Executes tasks through the runtime layer using agent definitions."""

    # Shared lock key prefix used by _claim_task / _release_task.
    _CLAIM_PREFIX = "task:active:"

    def __init__(
        self,
        *,
        store: TaskStore | None = None,
        workflow: TaskWorkflowService | None = None,
        agent_store: AgentStore | None = None,
        runtime_manager: RuntimeManager | None = None,
        workspace_root: str = ".",
        execution_timeout_s: float | None = None,
        company_graph_store: Any = None,
    ) -> None:
        self.store = store or get_task_store()
        self.workflow = workflow or TaskWorkflowService(store=self.store)
        self.agent_store = agent_store or get_agent_store()
        self.runtime_manager = runtime_manager or get_runtime_manager()
        self.workspace_root = workspace_root
        # Optional: only read for a company's task (tasks/company_repo.py), which
        # falls back to the shared store.
        self._company_graph_store = company_graph_store
        # Default raised 150s → 300s: a full agent run on the FREE cloud brain
        # makes several sequential LLM calls (plan → execute → verify → judge),
        # which routinely exceeds 150s and then fails + auto-retries — the
        # "Execution timed out after 150s" / "blocked after N dispatch attempts"
        # churn that made the board feel dead-slow. Giving runs room to *complete*
        # once beats failing and retrying many times. Tune via env.
        # PR #923: bumped default from 300s to 600s to match the chat agent-run
        # budget. A 300s timeout was too tight for NVIDIA NIM under load + Ollama
        # cold model loading. Combined with the new transient-timeout handling
        # (re-queue instead of hard-fail), 600s gives tasks room to complete
        # while still bounding a truly dead endpoint. Tune via env.
        # A dashboard change applies from the next run (execute re-reads it).
        self._follow_time_limit = not execution_timeout_s
        self.execution_timeout_s = execution_timeout_s or settings.task_execution_timeout_sec
        # In-memory set of task_ids currently being executed by this coordinator
        # instance.  Used by TaskDispatcher._reconcile() to determine which tasks
        # are active so stranded-task recovery skips them.
        self._active_task_ids: set[str] = set()

    async def execute(self, task_id: str) -> Task:
        _exec_start = time.time()
        claimed = await self._claim_task(task_id)
        if not claimed:
            # Either we already hold the lock or another process does — either way
            # skip this duplicate dispatch attempt.
            log.info("Task %s is already executing; skipping duplicate run request", task_id)
            existing = await self.store.get(task_id)
            if existing is None:
                raise ValueError(f"Task not found: {task_id}")
            return existing

        # Fixed for this run; a change meanwhile applies to the next one.
        limit_s = settings.task_execution_timeout_sec if self._follow_time_limit else self.execution_timeout_s

        # Track this task as active on this coordinator instance so the reconciler
        # knows to exclude it from stranded-task recovery.
        self._active_task_ids.add(task_id)

        task = await self.store.get(task_id)
        if task is None:
            await self._release_task(task_id)
            raise ValueError(f"Task not found: {task_id}")
        if not task.pending_agent_run:
            await self._release_task(task_id)
            return task
        task.rerun_requested = False  # this is that run

        # ── Outward-facing auto-gate ──
        # An autonomous CEO task never sets requires_approval, so the human-facing
        # gate below never fired for the work that actually leaves the repo
        # (commits + PR, deploy, release). When AGENCY_GATE_OUTWARD_FACING is on,
        # promote such a task to requires_approval on its first dispatch so it
        # parks at the gate and sends the Telegram Approve/Reject prompt. A task a
        # human already approved (execution_approved) is left alone.
        hard_limit = _is_hard_limit(task)
        if (_approved_automatically(task) and only_a_person_may_approve(task)) or _may_have_spent(task):
            task.execution_approved = False
        if (
            not task.requires_approval
            and not task.execution_approved
            and (hard_limit or (_gate_outward_facing_enabled() and _is_outward_facing(task)))
        ):
            task.requires_approval = True
            task.add_log(
                "Auto-gated: outward-facing task promoted to requires_approval "
                "(awaiting human approval before the agent runs).",
                event_type="approval_gate_promoted",
                actor="system:dispatcher",
                task_status=task.status,
                metadata={"reason": "hard_limit" if hard_limit else "outward_facing"},
            )

        # ── Pre-execution approval gate (Autonomy Charter Gate Matrix) ──
        # A risky/outward-facing task (requires_approval) must NEVER run before a
        # human approves. Park it here — BEFORE resolving the agent or invoking any
        # runtime — so autonomous dispatch cannot execute it. Clearing
        # pending_agent_run stops the dispatcher re-picking it; a best-effort
        # Telegram heads-up is pushed. Approval arrives via
        # TaskWorkflowService.approve_execution() (POST /api/tasks/{id}/approve-execution),
        # which sets execution_approved and re-queues the task.
        if task.requires_approval and not task.execution_approved:
            # Only notify once per undecided approval cycle: a re-park (e.g.
            # something re-armed pending_agent_run) must not spam Telegram, but
            # a decision (reject) followed by a human Retry starts a NEW cycle
            # that deserves a fresh notification.
            already_notified = False
            token = request_token(task)
            for e in task.execution_log:
                if e.event_type == "approval_gate":
                    # A changed request needs a new message: the old buttons refuse it.
                    seen = e.metadata or {}
                    already_notified = seen.get("token") == token and seen.get("told", True)
                elif (
                    e.event_type == "approval_decision"
                    and (e.metadata or {}).get("gate") == "pre_execution"
                ):
                    already_notified = False
            task.pending_agent_run = False
            by_reviewer = reviewer_decides(task)
            task.review_reason = ("⏸ The reviewer decides about this in a few minutes." if by_reviewer
                                  else why_a_person_is_asked(task))
            task.add_log(
                "Execution gated — the reviewer decides before the agent runs." if by_reviewer
                else "Execution gated — awaiting human approval before the agent runs.",
                event_type="approval_gate",
                actor="system:dispatcher",
                task_status=task.status,
                metadata={"gate": "pre_execution", "token": token, "told": already_notified or not by_reviewer},
            )
            await self.store.update(task)
            if not already_notified and not by_reviewer:
                self._notify_execution_gate(task)
            self._active_task_ids.discard(task_id)
            await self._release_task(task_id)
            return task

        # ── Brain-availability preflight (graceful degradation) ──
        # If NO LLM brain is configured anywhere, don't spin up a worktree and
        # hammer a dead endpoint (which would burn a full _DISPATCH_RETRY_LIMIT of
        # runtime retries per task). DEFER instead: keep the task queued
        # (pending_agent_run stays True, status stays TODO) so the dispatcher
        # auto-re-picks it the moment a brain is configured/reachable — no human
        # action, no FAILED tasks, no worktree churn. After _BRAIN_DEFER_LIMIT
        # deferrals, park it as BLOCKED so a permanently-misconfigured deploy
        # doesn't loop forever. The check fails open, so a configured brain (the
        # normal case) passes straight through with zero behaviour change.
        if not await _brain_is_configured():
            defer_events = 0
            for e in task.execution_log:
                if e.event_type == "runtime_retry_reset":
                    defer_events = 0
                elif e.event_type == "brain_unavailable":
                    defer_events += 1
            if defer_events >= _BRAIN_DEFER_LIMIT:
                task.pending_agent_run = False
                task.error_message = "No LLM brain configured (set NVIDIA_API_KEY)."
                self.workflow.transition(
                    task,
                    TaskStatus.BLOCKED,
                    actor="system:dispatcher",
                    blocked_reason=(
                        f"No LLM brain reachable after {defer_events} deferrals — "
                        "set NVIDIA_API_KEY (free) or configure a provider."
                    ),
                    message="Task blocked — no LLM brain reachable.",
                )
                log.error(
                    "Task %s blocked — no LLM brain configured after %d deferrals",
                    task.task_id, defer_events,
                )
            else:
                task.pending_agent_run = True  # stay on the dispatch queue
                task.review_reason = "⏸ Deferred — no LLM brain reachable (set NVIDIA_API_KEY)."
                task.add_log(
                    f"Execution deferred — no LLM brain configured "
                    f"(attempt {defer_events + 1}/{_BRAIN_DEFER_LIMIT}); "
                    "will retry automatically once a brain is set.",
                    level="warning",
                    event_type="brain_unavailable",
                    actor="system:dispatcher",
                    task_status=task.status,
                )
                log.warning(
                    "Task %s deferred — no LLM brain configured (attempt %d/%d)",
                    task.task_id, defer_events + 1, _BRAIN_DEFER_LIMIT,
                )
            await midrun.save_start(self.store, task)
            self._active_task_ids.discard(task_id)
            await self._release_task(task_id)
            return task

        binding = await _runs.bind(self.store, task)
        spec: TaskSpec | None = None
        handed_over = False
        try:
            agent = await self._resolve_agent(task)

            self.workflow.transition(
                task,
                TaskStatus.IN_PROGRESS,
                actor=f"agent:{agent.agent_id}" if agent else "system:dispatcher",
                message=f"Execution started for task {task.task_id}",
                pending_agent_run=False,
            )
            # This run's start, not the first run's: self-heal measures "stuck" from it,
            # and a retried task kept its first start and was pulled within minutes.
            task.started_at = time.time()
            task.add_log(
                "Resolved execution context",
                event_type="execution_context",
                actor=f"agent:{agent.agent_id}" if agent else "system:dispatcher",
                task_status=task.status,
                metadata={
                    "agent_id": agent.agent_id if agent else None,
                    "runtime_id": task.runtime_id or (agent.runtime_id if agent else None),
                    "model": task.model_preference or (agent.model if agent else None),
                },
            )
            await midrun.save_start(self.store, task, _must_ask)
            await _runs.mark(binding, RunState.RUNNING)

            may_ship = await _owner_may_ship_code(task.owner_id)
            company_repo = await _company_ship_context(task, self._company_graph_store) if may_ship else None
            spec = self._build_spec(task, agent, may_ship=may_ship, limit_s=limit_s, company_repo=company_repo)
            spec.run_once = _is_spending(task)
            # Per-agent memory (services/agent_memory): the agent's index notes and
            # the notes relevant to this task ride along with the instruction.
            memory_key = await resolve_memory_key(agent.agent_id if agent else None, task_owner=task.owner_id,
                                                  agent_owner=agent.owner_id if agent else None)
            spec.instruction = await with_agent_memory(
                spec.instruction, memory_key, f"{task.title}\n{task.description or ''}",
            )
            # The knowledge base (docs, past tasks, company knowledge) rides along
            # too; before this it was recorded but never read by any agent.
            spec.instruction = await with_knowledge_base(
                spec.instruction, f"{task.title}\n{task.description or ''}",
                company_id=task.company_id, exclude_slug=f"task-{task.task_id}",
            )

            # ── Workflow phase: CLASSIFY then EXECUTE ──
            domain = classify_domain(f"{task.title} {task.description}")
            task.workflow_phase = WorkflowPhase.CLASSIFY.value
            task.add_log(
                f"Workflow: classified domain='{domain}'",
                event_type="workflow_classify",
                actor="system:workflow",
                metadata={"domain": domain},
            )
            await midrun.save_running(self.store, task)
            task.workflow_phase = WorkflowPhase.EXECUTE.value
            task.add_log(
                "Workflow: executing",
                event_type="workflow_execute",
                actor="system:workflow",
            )
            await midrun.save_running(self.store, task)
            # Sanctioned autonomous execution path: the TaskExecutionCoordinator is
            # driven by the background TaskDispatcher and (via the scheduler) by the
            # CEO Agency. Tasks have their own approval workflow (requires_approval →
            # IN_REVIEW), so they do not need the WorkflowOrchestrator's per-request
            # ApprovalGate. Set the orchestrator bypass (async-safe ContextVar,
            # isolated to this asyncio task) so the runtime's AgentRunner.run() is not
            # blocked under the default AGENCY_WORKFLOW_MODE=orchestrator. The direct
            # /runtimes/{id}/execute API stays gated because it does not set this.
            import services.workflow_orchestrator as _wo

            _bypass_token = _wo._BYPASS.set(True)
            handed_over = True
            try:
                with usage_ledger.tally() as spent:
                    try:
                        result, decision = await asyncio.wait_for(
                            _runs.guard(binding, self.runtime_manager.execute(spec)),
                            timeout=limit_s,
                        )
                        if not spent.calls:  # a runtime with its own model reports its own usage
                            spent.tokens = int(result.tokens_used or 0)
                            spent.cost_usd = float(result.cost_usd or 0.0)
                    finally:  # a failed or timed out attempt spent tokens too
                        await _runs.add_usage(binding, spent.tokens, spent.cost_usd)
            finally:
                _wo._BYPASS.reset(_bypass_token)

            task.last_runtime_id = decision.selected_runtime_id
            task.last_model_used = result.model_used or decision.model_used
            task.tokens_used = spent.tokens or result.tokens_used
            task.cost_usd = spent.cost_usd if spent.calls else result.cost_usd
            task.result = result.output
            task.error_message = None
            task.add_log(
                f"Runtime selected: {decision.selected_runtime_id}",
                event_type="runtime_selected",
                actor="system:dispatcher",
                task_status=task.status,
                runtime_id=decision.selected_runtime_id,
                model_used=result.model_used or decision.model_used,
                metadata={
                    "reason": decision.reason,
                    "fallback_runtime_id": decision.fallback_runtime_id,
                    "fallback_attempted": decision.fallback_attempted,
                },
            )

            await self._apply_result(task, agent, result)
            await record_task_outcome(
                memory_key, task_id=task.task_id, title=task.title, success=result.success,
                output="\n\n".join(filter(None, [result.output, (result.metadata or {}).get("agent_comment")])),
                verdict=task.verification.verdict if task.verification else None,
            )
            task.workflow_phase = WorkflowPhase.VERIFY.value
            await _runs.mark(binding, RunState.VERIFYING)
            task.add_log(
                "Workflow: verifying result",
                event_type="workflow_verify",
                actor="system:workflow",
            )
            # Langfuse trace: task executed successfully
            try:
                from langfuse_obs import emit_agency_observation
                emit_agency_observation(
                    operation="task_execute",
                    actor="system:coordinator",
                    task_id=task.task_id,
                    task_title=task.title,
                    task_type=task.task_type,
                    status="ok",
                    duration_ms=int((time.time() - _exec_start) * 1000) if _exec_start else 0,
                    model=result.model_used,
                    output_text=result.output[:2000] if result.output else None,
                    metadata={"runtime_id": decision.selected_runtime_id},
                )
            except Exception:
                pass
        except asyncio.TimeoutError:
            message = (
                f"Execution timed out after {limit_s:.0f}s"
            )
            log.error("Task %s %s", task.task_id, message)
            task.error_message = message
            # PR #923: treat execution timeout as TRANSIENT (re-queue) instead
            # of hard-failing the task. A timeout usually means the LLM endpoint
            # is overloaded or slow (e.g. NVIDIA NIM under load, or a cold
            # Ollama model loading for the first time) — NOT a task defect.
            # Hard-failing meant every timed-out task was permanently stuck
            # (pending_agent_run=False) and never picked up again, even after
            # the backend recovered. Re-queueing gives the task another chance
            # on the next dispatch cycle. The _requeue_or_block_unavailable
            # helper handles the retry-count cap + eventual BLOCKED transition.
            self._requeue_or_block_unavailable(task, asyncio.TimeoutError(), what=message)
            from agent.lessons import record_task_timeout_async
            await record_task_timeout_async(task.title, task.goal or task.title, message)
            # Langfuse trace: task timed out
            try:
                from langfuse_obs import emit_agency_observation
                emit_agency_observation(
                    operation="task_execute",
                    actor="system:coordinator",
                    task_id=task.task_id,
                    task_title=task.title,
                    task_type=task.task_type,
                    status="timeout",
                    duration_ms=int((time.time() - _exec_start) * 1000),
                    error=message,
                )
            except Exception:
                pass
        except _runs.RunCancelled:
            self.workflow.transition(
                task, TaskStatus.WONT_DO, actor="system:run-cancel",
                message="Run cancelled by request",
            )
        except RuntimeUnavailableError as exc:
            # No healthy runtime was available at dispatch time.  Re-queue the
            # task instead of failing it so the next dispatcher cycle retries.
            self._requeue_or_block_unavailable(task, exc, what="No runtime available")
        except Exception as exc:
            # A brain/LLM-endpoint connectivity failure is transient/operator-fixable
            # (the configured brain is momentarily unreachable), NOT a task defect —
            # re-queue it like RuntimeUnavailableError instead of marking it
            # permanently FAILED. Everything else is a genuine failure.
            if _is_transient_error(exc):
                self._requeue_or_block_unavailable(task, exc, what="Transient provider/sandbox error")
            else:
                log.error("Error executing task %s: %s", task.task_id, exc, exc_info=True)
                task.error_message = str(exc)
                self.workflow.transition(
                    task,
                    TaskStatus.FAILED,
                    actor="system:coordinator",
                    message=f"Execution failed: {exc}",
                )
                # Langfuse trace: task failed
                try:
                    from langfuse_obs import emit_agency_observation
                    emit_agency_observation(
                        operation="task_execute",
                        actor="system:coordinator",
                        task_id=task.task_id,
                        task_title=task.title,
                        task_type=task.task_type,
                        status="failed",
                        duration_ms=int((time.time() - _exec_start) * 1000),
                        error=str(exc)[:500],
                    )
                except Exception:
                    pass
        finally:
            if not handed_over or spec is None or spec.started is False:
                task.add_log("No runtime was given the task", event_type=_NOT_STARTED, actor="system:dispatcher",
                             task_status=task.status)
            if await self._reopened_meanwhile(binding, task):
                saved = False
                await _runs.mark(binding, RunState.CANCELLED, "closed and reopened while it was running")
            else:
                await midrun.finish(self.store, self.workflow, task)
                # Fenced: a worker whose lease was taken over drops its result here.
                saved = await _runs.settle(self.store, binding, task)
            await _runs.unbind(binding, task)
            await self._release_task(task_id)
            self._active_task_ids.discard(task_id)
            if saved:
                notify_if_held(task)
        return task

    async def _reopened_meanwhile(self, binding: Any, task: Task) -> bool:
        """What a person did to the task while it ran wins over this run's outcome.

        Closed: the outcome is replaced by Won't Do. Closed and reopened: True, the
        stored task belongs to a new run and must not be written by this one.
        """
        if not await _runs.stop_requested(binding):
            return False
        try:
            stored = await self.store.get(task.task_id)
        except Exception:
            log.warning("Task %s: could not read it before the final write", task.task_id, exc_info=True)
            return False
        if stored is None:
            return False
        if stored.status is TaskStatus.WONT_DO:
            if task.status is not TaskStatus.WONT_DO:
                self._keep_closed(task)
            return False
        return stored.current_run_id != (binding.run_id or binding.watch_run_id)

    @staticmethod
    def _keep_closed(task: Task) -> None:
        """The run ended before it saw that it was cancelled: its outcome must not reopen the task.

        Set directly: the outcome being replaced was never saved, so this is no transition.
        """
        outcome = task.status.value
        task.status = TaskStatus.WONT_DO
        task.pending_agent_run = False
        task.review_reason = task.blocked_reason = task.retry_not_before = None
        task.completed_at = task.completed_at or time.time()
        task.add_log(f"Closed while it was running; the run's own outcome ({outcome}) was not used",
                     event_type="status_changed", actor="system:run-cancel", task_status=task.status)

    def _requeue_or_block_unavailable(self, task: Task, exc: BaseException, *, what: str) -> None:
        """Re-queue a task that couldn't run because no runtime/brain was available.

        Counts ``runtime_unavailable`` events since the most recent
        ``runtime_retry_reset`` (so a human retry/follow-up resets the budget) and
        re-queues up to ``_DISPATCH_RETRY_LIMIT`` times before parking the task as
        BLOCKED. Shared by the ``RuntimeUnavailableError`` handler and the
        brain/connection-error path so both degrade identically instead of one
        re-queueing and the other hard-failing.
        """
        if outage.is_outage(exc):
            if outage.defer(task, exc):
                return
            # The configured outage window is spent. Ordinary retry accounting
            # would grant another _DISPATCH_RETRY_LIMIT deferrals on a runtime
            # that is still down, so park the task now instead.
            log.error("Task %s blocked: the outage window expired (%s): %s", task.task_id, what, exc)
            task.error_message = str(exc)
            # Parked, not queued: the dispatcher must not pick it up again.
            task.pending_agent_run = False
            task.retry_not_before = None
            self.workflow.transition(
                task,
                TaskStatus.BLOCKED,
                actor="system:coordinator",
                blocked_reason=f"{what}: the outage outlasted the configured wait window: {exc}",
                message=f"Task blocked — {what.lower()}: the outage outlasted the configured wait window",
            )
            return
        unavailable_events = 0
        for e in task.execution_log:
            if e.event_type == "runtime_retry_reset":
                unavailable_events = 0
            elif e.event_type == "runtime_unavailable":
                unavailable_events += 1
        if unavailable_events >= _DISPATCH_RETRY_LIMIT:
            log.error(
                "Task %s blocked after %d failed dispatch attempts (%s): %s",
                task.task_id, unavailable_events, what, exc,
            )
            task.error_message = str(exc)
            self.workflow.transition(
                task,
                TaskStatus.BLOCKED,
                actor="system:coordinator",
                blocked_reason=f"{what} after {unavailable_events} attempts: {exc}",
                message=f"Task blocked — {what.lower()} after {unavailable_events} retries",
            )
        else:
            log.warning(
                "Task %s re-queued — %s (attempt %d/%d): %s",
                task.task_id, what.lower(), unavailable_events + 1, _DISPATCH_RETRY_LIMIT, exc,
            )
            # Restore pending state so the dispatcher picks it up again.
            task.pending_agent_run = True
            task.retry_not_before = time.time() + retry_backoff_s(unavailable_events)
            if task.status == TaskStatus.IN_PROGRESS:
                task.status = TaskStatus.TODO
            task.add_log(
                f"{what} (attempt {unavailable_events + 1}/{_DISPATCH_RETRY_LIMIT}): {exc}",
                level="warning",
                event_type="runtime_unavailable",
                actor="system:coordinator",
                task_status=task.status,
            )

    async def _claim_task(self, task_id: str) -> bool:
        # The token stays in tasks.run_lease; _runs.bind reads it for the heartbeat.
        return await claim_task_run_token(self.store, task_id) is not None

    async def _release_task(self, task_id: str) -> None:
        await release_task_run(self.store, task_id)

    _PRIORITY_EMOJI = {
        "urgent": "\U0001f534",  # red circle
        "high": "\U0001f7e0",  # orange circle
        "medium": "\U0001f7e1",  # yellow circle
        "low": "\U0001f7e2",  # green circle
    }

    @staticmethod
    def _risk_class_hint(task: Task) -> str:
        """One-line human explanation of why this task needs human approval.

        Reads risk triggers from tags + task_type + the existing review_reason
        so end-users can decide without opening the dashboard. ``review_reason``
        is human-typed context and ALWAYS wins over the task_type heuristic
        (an operator who wrote "compliance requested human review" should see
        exactly that string, not "self-repo code changes (commits + PR
        opened)" \u2014 even when task_type is "general"). Returns the
        catch-all ``"outward-facing / risky side-effects"`` so the section is
        never empty for a gated task with neither tags nor review_reason.
        """
        tags = {t for t in (task.tags or [])}
        hints: list[str] = []
        for tag in sorted(tags):
            if tag.startswith("risk:"):
                hints.append(tag.split(":", 1)[1])
        for known in ("code-change", "external-write", "pr-opened", "deploy", "irreversible"):
            if known in tags:
                hints.append(known)
        # task_type heuristic runs ONLY when no human-written review_reason
        # exists \u2014 review_reason is operator-typed context and always wins.
        if task.        task_type in {"issue", "portfolio_initiative", "quick_note"} \
                and not task.review_reason:
            hints.append("self-repo code changes (commits + PR opened)")
        if task.review_reason:
            hints.append(task.review_reason)
        if not hints:
            return "outward-facing / risky side-effects"
        return ", ".join(hints)

    @staticmethod
    def _resolve_agent_label(task: Task) -> str:
        """Best-effort label of who will run this task once approved.

        Returns ``task.agent_id`` if pre-assigned, else "auto-selected
        specialist" \u2014 the dispatcher picks one on the next execute()
        cycle. We do NOT block on agent-store lookups here because the
        notification must be sync-fast during the dispatcher's gate.
        """
        if task.agent_id:
            return task.agent_id
        return "auto-selected specialist"

    @staticmethod
    def _dashboard_task_url(task_id: str) -> str:
        """PUBLIC_URL-anchored dashboard deep link for the task detail.

        Returns empty string when ``PUBLIC_URL`` is unset, in which case the
        caller omits the section cleanly. A missing dashboard URL must NOT
        produce a broken link \u2014 the operator fell through to Telegram
        because they couldn't reach the UI in the first place.
        """
        base = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
        if not base:
            return ""
        return f"{base}/v5/work?task={task_id}"

    @staticmethod
    def _notify_execution_gate(task: Task) -> None:
        """Best-effort Telegram heads-up that a task is parked awaiting approval.

        Inline keyboard Approve/Reject so the operator can act directly from
        Telegram. The body answers the four questions that matter to a human
        reviewer holding a phone, in the same order every time so the message
        is scannable:

          1. WHAT is this task?     -> title + full description (not truncated)
          2. WHY does it need me?   -> risk-class hint derived from tags
          3. WHO will run it?       -> assigned agent or "auto-selected"
          4. WHERE do I see more?   -> PUBLIC_URL/v5/work?task=<id> link

        Silent on error \u2014 the notification is best-effort and must never
        crash the dispatcher's pre-execution gate.
        """
        try:
            from telegram_service import (
                NotificationDispatcher,
                _code_md_v1,
                _escape_md_v1,
                _redact_for_notification,
            )

            nd = NotificationDispatcher()
            if not nd.telegram_token or not nd.telegram_chat_ids:
                return

            priority = (task.priority.value if task.priority else "medium")
            emoji = TaskExecutionCoordinator._PRIORITY_EMOJI.get(priority, "\U0001f7e1")
            title_safe = _escape_md_v1(_redact_for_notification(task.title or "")[:160])

            lines = [
                "\u23f8 *Task awaiting your approval*",
                "",
                title_safe,  # not bold: inside *...* Telegram ends at any "*", escaped or not
                f"`{task.task_id}`",
                f"{emoji} *{priority.capitalize()}* \u00b7 "
                f"{_escape_md_v1((task.task_type or 'general')[:100])} \u00b7 "
                f"from {_code_md_v1((task.owner_id or 'unknown')[:200])}",
            ]

            # 1. WHAT is this task? \u2014 full description (no 280-char
            # truncation the user complained about in issue #1072), kept
            # under Telegram's 4096 hard cap.
            if task.description:
                desc = _redact_for_notification(task.description)
                if len(desc) > 1500:
                    desc_safe = _escape_md_v1(desc[:1500]) + " \u2026 (full text on dashboard)"
                else:
                    desc_safe = _escape_md_v1(desc)
                lines.extend([
                    "",
                    "\U0001f4dd *What this task is:*",
                    desc_safe,
                ])

            # 2. WHY does it need human approval? \u2014 derived from tags.
            risk = _escape_md_v1(_redact_for_notification(TaskExecutionCoordinator._risk_class_hint(task))[:500])
            if risk:
                lines.extend([
                    "",
                    f"\u26a0\ufe0f *Why this needs your approval:* {risk}",
                ])

            # 3. WHO will run it?
            agent_label = TaskExecutionCoordinator._resolve_agent_label(task)
            if agent_label:
                lines.extend([
                    "",
                    f"\U0001f916 *Agent that will run:* {_code_md_v1(agent_label[:200])}",
                ])

            # 4. WHERE do I see more?
            dash_url = TaskExecutionCoordinator._dashboard_task_url(task.task_id)
            if dash_url:
                lines.extend([
                    "",
                    f"\U0001f517 [Inspect on dashboard]({dash_url})",
                ])

            lines.append(
                "Tap \u2705 Approve to let the agent proceed, or \u274c Reject "
                "to BLOCK this task."
            )
            # Every free text above is cut, so this stays under Telegram's 4096 characters
            # (counted without the escapes). A cut here could split an entity or drop the link.
            msg = "\n".join(lines)

            token = request_token(task)
            keyboard = [[
                {"text": "\u2705 Approve", "callback_data": f"task:approve:{task.task_id}:{token}"},
                {"text": "\u274c Reject", "callback_data": f"task:reject:{task.task_id}:{token}"},
            ]]
            nd._send_telegram_keyboard(msg, keyboard)
        except Exception:
            log.warning("Could not send the approval request for %s", task.task_id, exc_info=True)

    async def _resolve_agent(self, task: Task) -> AgentDefinition | None:
        if task.agent_id:
            agent = await self.agent_store.get(task.agent_id, owner_id=None)
            if agent:
                agent.record_use()
                await self.agent_store.update(agent)
                return agent

        if task.agent_id:
            log.warning("Assigned agent %s not found; falling back to task configuration", task.agent_id)
        auto_assigned = await self.workflow._select_agent(task)
        if auto_assigned is not None:
            previous = task.agent_id
            task.agent_id = auto_assigned.agent_id
            task.add_log(
                f"Auto-assigned to {auto_assigned.name}",
                event_type="agent_auto_assigned",
                actor="system:auto-assignment",
                task_status=task.status,
                metadata={
                    "previous_agent_id": previous,
                    "agent_id": auto_assigned.agent_id,
                    "runtime_id": auto_assigned.runtime_id,
                },
            )
            await midrun.save_start(self.store, task, _must_ask)
            auto_assigned.record_use()
            await self.agent_store.update(auto_assigned)
            return auto_assigned
        return None

    def _build_spec(self, task: Task, agent: AgentDefinition | None, *, may_ship: bool = True,
                    limit_s: float | None = None, company_repo: dict[str, Any] | None = None) -> TaskSpec:
        task_type = task.task_type or (agent.task_types[0] if agent and agent.task_types else "general")
        runtime_preference = task.runtime_id or (agent.runtime_id if agent else None) or "internal_agent"
        if not may_run_tasks(runtime_preference):
            runtime_preference = "internal_agent"  # works in the same sandboxes, and can resume
        model_preference = task.model_preference or (agent.model if agent else None)
        # Always allow paid-free escalation to Nvidia NIM (it's free)
        allow_paid_escalation = True

        context = {
            # Who runs this and whether it was itself delegated; AgentRunner.run binds it
            # for the delegation tools (agent/delegation.py). Additive: nothing else reads it.
            "delegation": {
                "owner_id": task.owner_id,
                "task_id": task.task_id,
                "delegated": task.source == "agent-delegation" or "agent-delegated" in (task.tags or []),
            },
            "task": {
                "title": task.title,
                "description": task.description,
                "prompt": task.prompt,
                "tags": task.tags,
                "requires_approval": task.requires_approval,
            },
            "agent": {
                "agent_id": agent.agent_id if agent else None,
                "name": agent.name if agent else "Default Agent",
                "system_prompt": agent.system_prompt if agent else "",
                "cost_policy": agent.cost_policy if agent else "local_only",
                "task_types": agent.task_types if agent else [],
            },
            "comments": [comment.model_dump() for comment in discussion(task)[-20:]],
            "history": [entry.model_dump() for entry in task.execution_log[-20:]],
            # Structured conversation history for the runtime's AgentRunner
            # (it reads context["conversation"]). This is what carries follow-up
            # instructions and prior agent replies across re-runs — without it,
            # a re-queued task would lose the thread.
            "conversation": [
                {
                    "role": "assistant"
                    if comment.author.startswith(("agent:", "runtime:"))
                    else "user",
                    "content": comment.body,
                }
                for comment in discussion(task)[-20:]
            ],
            # The runner stops between steps before this is spent, so a task
            # that outgrows the hard timeout below returns its finished steps
            # instead of being cancelled mid-step with nothing to show. 10% is
            # held back for the judge call and worktree teardown. An absolute
            # wall-clock deadline, not a duration: the runtime manager retries
            # a failed run on a fallback runtime (Hermes forwards this context
            # over HTTP), and a duration restarted on every retry while the
            # hard timeout kept counting.
            "time_budget_deadline": time.time() + (limit_s or self.execution_timeout_s) * 0.9,
        }
        if settings.task_resume_enabled:
            # Same task text and discussion: the next attempt goes on from the steps
            # this one finishes (agent/run_resume.py).
            context["resume"] = {"key": task.task_id, "fingerprint": task_fingerprint(
                task.title, task.description, task.prompt, [c.body for c in discussion(task)])}

        # A company's changes go to its own repository or nowhere, never to the agency's.
        if may_ship and _ships_code(task, task_type):
            if company_id_of(task):
                context.update(company_repo or {})
            else:
                self._inject_self_repo_ship_context(task, context)

        return TaskSpec(
            task_id=task.task_id,
            instruction=self._compose_instruction(task, agent),
            task_type=task_type,
            workspace_path=self.workspace_root,
            model_preference=model_preference,
            provider_preference=runtime_preference,
            allow_paid_escalation=allow_paid_escalation,
            # Without it every runtime used its 300 s default: Hermes was abandoned
            # after five minutes and a second agent started on the same task.
            timeout_sec=int(limit_s or self.execution_timeout_s),
            context=context,
        )

    def _inject_self_repo_ship_context(self, task: Task, context: dict[str, Any]) -> None:
        """Inject auto_commit + repo context for self-repo ship-code tasks.

        Without repo_url/base_branch/github_token/auto_commit injected here,
        the runtime has nothing to commit or push to: the agent applies its
        changes to an isolated worktree that is deleted unconditionally after
        the run (``InternalAgentAdapter._remove_worktree``), so the work was
        silently discarded — the task showed DONE with a text summary but no
        code ever reached git. ``auto_commit`` only makes git commits happen
        locally; it is the runtime's own ``AGENT_AUTO_PR_ENABLED`` check
        (``agent/loop.py::_auto_push_and_pr``, already true in
        ``render.yaml``) that pushes a feature branch and opens a PR.
        ``GitHubTools`` is constructed with ``agent_initiated=True``
        (``agent/loop.py``), so ``agent/autonomy_gate.py`` hard-blocks any
        write to master/main and any PR merge regardless of this flag: the
        worst case is a PR never opens, never that master gets touched.

        Flag-gated (default ON) — ``packages.config.settings`` is the
        rollback lever, matching the portfolio-materializer / model-catalog
        flag pattern already used in this codebase. Never raises — falls
        back to report-only execution on any resolution failure.
        """
        try:
            from packages.config import settings
            self_repo_enabled = settings.is_self_repo_auto_commit_enabled
        except Exception:
            self_repo_enabled = True  # fail-open, matches other flags in this file

        if not self_repo_enabled:
            log.debug(
                "Task %s: SELF_REPO_AUTO_COMMIT_ENABLED=false — running "
                "report-only (no commit/PR)", task.task_id,
            )
            return

        try:
            import agent.agency as _ag
            repo = _ag._gh_repo()
            token = _ag._gh_token()
            if repo and token:
                context["repo_url"] = f"https://github.com/{repo}"
                context["base_branch"] = "master"
                context["github_token"] = token
                context["auto_commit"] = True
            else:
                log.debug(
                    "Task %s: no GitHub repo/token configured — running "
                    "report-only (no commit/PR)", task.task_id,
                )
        except Exception as exc:
            log.debug(
                "Task %s self-repo context resolution failed (continuing "
                "report-only): %s", task.task_id, exc,
            )

    async def _independent_check(self, task: Task, result: TaskResult, raw_result: Any) -> Any:
        """Rule 49 for runtimes with no judge of their own: run the independent
        verifier (tasks/independent_verifier.py) and use its result instead."""
        from tasks import independent_verifier as iv

        if not (iv.enabled() and iv.needs_independent_check(result.runtime_id, raw_result)):
            return raw_result
        checked = await iv.verify(task, result)
        if checked is None:
            return raw_result
        gap = checked.get("verifier_gap")
        task.add_log(
            f"Independent verifier checked the {result.runtime_id} run"
            + (f" ({gap})" if gap else ""),
            event_type="verification_run",
            actor=iv.VERIFIER,
            task_status=task.status,
            metadata={"pr_url": checked.get("pr_url"), "verdict": checked["judge"].get("verdict")},
        )
        return checked

    async def _apply_result(self, task: Task, agent: AgentDefinition | None, result: TaskResult) -> None:
        metadata = result.metadata or {}
        no_brain = not result.success and outage.result_is_outage(result.output, metadata)
        actor = f"agent:{agent.agent_id}" if agent else f"runtime:{result.runtime_id}"
        task.add_log(
            "Execution completed" if result.success else "Execution failed",
            event_type="execution_finished" if result.success else "execution_failed",
            actor=actor,
            task_status=task.status,
            runtime_id=result.runtime_id,
            model_used=result.model_used,
            tokens=result.tokens_used,
            raw_trace=metadata.get("raw_trace"),
            metadata={
                "provider_used": result.provider_used,
                "artifacts": result.artifacts,
                "tool_calls": result.tool_calls,
                "execution_time_ms": result.execution_time_ms,
                "brain_answered": not no_brain,
            },
        )

        if not result.success and metadata.get("interrupted") == TIME_BUDGET:
            steps = (metadata.get("raw_result") or {}).get("steps") or []
            planned = ((metadata.get("raw_result") or {}).get("plan") or {}).get("steps") or []
            done = sum(1 for s in steps if s.get("status") == "applied")
            if outage.continue_later(task, done, len(planned)):
                return

        if no_brain:
            # The run failed because every brain provider was rate-limited, not
            # because of the task. Some runtimes report that as a failed result
            # instead of raising, so it needs the same capped re-queue.
            task.error_message = result.output
            if metadata.get("sandbox_lost"):
                self._requeue_or_block_unavailable(
                    task, outage.SandboxOutage(metadata["sandbox_lost"], int(metadata.get("steps_done") or 0)),
                    what="No sandbox available",
                )
                return
            self._requeue_or_block_unavailable(
                task, outage.BrainOutage((result.output or "")[:300]),
                what="Brain capacity exhausted",
            )
            return

        if not result.success:
            task.error_message = result.output
            # Post the agent_comment as a task comment EVEN on the FAILED path
            # so the operator can see the per-step failure details (the
            # "report" field from agent/loop.py::_build_report). Without this,
            # a failed task shows only the terse error_message and the
            # detailed failure analysis is silently dropped.
            agent_comment = metadata.get("agent_comment")
            if agent_comment:
                self.workflow.add_comment(task, author=actor, body=agent_comment)
            for body in metadata.get("edit_comments") or []:
                self.workflow.add_comment(task, author=actor, body=body, kind="edits")
            self.workflow.transition(
                task,
                TaskStatus.FAILED,
                actor=actor,
                message=f"Execution failed on runtime {result.runtime_id}",
            )
            return

        agent_comment = metadata.get("agent_comment")
        if agent_comment:
            self.workflow.add_comment(task, author=actor, body=agent_comment)
        for body in metadata.get("edit_comments") or []:
            self.workflow.add_comment(task, author=actor, body=body, kind="edits")

        # Only this run's verdict counts; anything already on the task was about
        # earlier work.
        raw_result = await self._independent_check(task, result, metadata.get("raw_result"))
        task.verification, note = task_verdict(task, raw_result)
        if task.verification is not None and raw_result is not metadata.get("raw_result"):
            task.verification.verifier = "agent:verifier"
        if note:
            task.add_log(note, event_type="verification_unbacked", actor=actor, task_status=task.status)

        next_status = metadata.get("task_status")
        failed_verdict = task.verification is not None and not task.verification.passed
        if failed_verdict and next_status in (None, TaskStatus.DONE.value, TaskStatus.IN_REVIEW.value):
            # A failed verdict goes through the rule-49 gate (rework, then FAILED)
            # even when the runtime asked for review: the internal agent does so
            # for every requires_approval task (Codex review on #1762).
            next_status = TaskStatus.DONE.value
        if task.requires_approval and next_status in (None, TaskStatus.DONE.value) and not failed_verdict:
            next_status = TaskStatus.IN_REVIEW.value
            metadata.setdefault("review_reason", "Awaiting approval before completion")
        hold = approval_reason(raw_result) if task.verification is not None and task.verification.passed else None
        if hold:
            # Verification is not authorization: a verified high-risk change waits
            # for a person, tagged so the review autopilot leaves it alone. The tag
            # goes on whatever review path the task takes (requires_approval, an
            # explicit in_review), or the autopilot would complete it.
            tag_high_risk(task)
            if next_status in (None, TaskStatus.DONE.value):
                next_status = TaskStatus.IN_REVIEW.value
                metadata["review_reason"] = hold

        if next_status == TaskStatus.BLOCKED.value:
            self.workflow.transition(
                task,
                TaskStatus.BLOCKED,
                actor=actor,
                blocked_reason=metadata.get("blocked_reason") or "Agent reported a blocker",
                message=f"Execution blocked on runtime {result.runtime_id}",
            )
        elif next_status == TaskStatus.IN_REVIEW.value:
            self.workflow.transition(
                task,
                TaskStatus.IN_REVIEW,
                actor=actor,
                review_reason=metadata.get("review_reason") or "Awaiting review",
                message=f"Execution finished and moved to review on runtime {result.runtime_id}",
            )
        else:
            self.workflow.transition(
                task,
                TaskStatus.DONE,
                actor=actor,
                message=f"Execution finished successfully on runtime {result.runtime_id}",
            )

    def _compose_instruction(self, task: Task, agent: AgentDefinition | None) -> str:
        parts: list[str] = []
        # BUG-07 fix: the system prompt is already available to the runtime via
        # _build_spec()'s context.agent.system_prompt field. Prepending it here
        # bloated task comments and logs with the full agent system prompt, making
        # them unreadable. The instruction should carry only task-specific content.
        parts.append(f"Task title: {task.title}")
        ancestry = goal_ancestry_block(task)
        if ancestry:
            parts.append(ancestry)
        if task.description:
            parts.append(f"Task description:\n{task.description.strip()}")
        if task.prompt:
            parts.append(f"Task prompt:\n{task.prompt.strip()}")
        if talk := discussion(task):
            comment_lines = [
                f"- {comment.author}: {comment.body}"
                for comment in talk[-10:]
            ]
            parts.append("Task discussion:\n" + "\n".join(comment_lines))
        if task.review_reason:
            parts.append(f"Review context:\n{task.review_reason}")
        if task.blocked_reason:
            parts.append(f"Blocked context:\n{task.blocked_reason}")
        return "\n\n".join(parts)
