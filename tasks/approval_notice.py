"""What the operator is asked to approve over Telegram, and the notice for finished work.

The gate before a run sends its own message with Approve/Reject buttons
(``TaskExecutionCoordinator._notify_execution_gate``). Those buttons start a
run, so this notice for work that has already run carries none.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

log = logging.getLogger("qwen-proxy")


def request_token(task: Any) -> str:
    """Short digest of what a person approves: the task's instructions and who runs them.

    The Approve/Reject buttons carry it, so a button on an old message cannot decide
    about instructions that changed after the message was sent. Past decisions and parked
    runs count too: a new question about the same task needs a new message.
    """
    from tasks.models import discussion

    parts = [task.title, task.description, task.prompt, task.task_type, task.agent_id, task.runtime_id,
             task.model_preference, task.goal, task.goal_chain, task.blocked_reason, sorted(task.tags or []),
             [c.body for c in discussion(task)],
             sum(e.event_type in ("approval_decision", "run_parked") for e in task.execution_log)]
    return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()[:12]


def nobody_was_told(task: Any) -> bool:
    """True when *task* was parked for the review autopilot alone and no person got a message about it.

    Entries written before 2026-12-31 say nothing about it; back then a message was always sent.
    """
    told = not any(e.event_type == "review_autopilot_declined" for e in task.execution_log)  # declined, never parked
    for entry in task.execution_log:
        if entry.event_type == "approval_gate":
            told = (entry.metadata or {}).get("told", True)
        elif entry.event_type == "approval_decision" and (entry.metadata or {}).get("gate") == "pre_execution":
            told = True
    return not told


def awaits_execution_approval(task: Any) -> bool:
    """True while a person still has to approve *task* before it runs."""
    from tasks.models import TaskStatus

    return (task.requires_approval and not task.execution_approved
            and task.status in (TaskStatus.TODO, TaskStatus.IN_PROGRESS))


def stale_reason(task: Any, token: str) -> str | None:
    """Why a button with *token* may no longer decide about *task*; None when it may."""
    if not awaits_execution_approval(task):
        return "This task is no longer waiting for approval."
    if token != request_token(task):
        return "This task changed after this message was sent."
    return None


def notify_if_held(task: Any) -> None:
    """Send one Telegram notice if *task* is held for approval. Best effort: never raises.

    Call it after the task is saved: a worker that lost its lease drops its result,
    and must not announce it.
    """
    from tasks.models import TaskStatus
    from tasks.verification import HIGH_RISK_TAG, has_passing_verdict

    # The tag outlives a retry, the verdict does not: a rerun without one waits for a check.
    if (task.status != TaskStatus.IN_REVIEW or HIGH_RISK_TAG not in (task.tags or [])
            or not has_passing_verdict(task)):
        return
    from tasks.service import reviewer_decides

    if reviewer_decides(task):
        return  # the review autopilot completes it
    try:
        from tasks.service import TaskExecutionCoordinator
        from telegram_service import NotificationDispatcher, _escape_md_v1, _redact_for_notification

        title = _escape_md_v1(_redact_for_notification(task.title or "")[:160])
        lines = [
            "\u23f8 *Finished work is waiting for your approval*",
            "",
            title,
            f"`{task.task_id}`",
            _escape_md_v1(_redact_for_notification(task.review_reason or "")[:500]),
            "Open the task in the Review column to approve it.",
        ]
        url = TaskExecutionCoordinator._dashboard_task_url(task.task_id)
        if url:
            lines.append(f"[Open the task]({url})")
        NotificationDispatcher()._notify_telegram("\n".join(lines))
    except Exception:
        log.warning("Could not send the approval notice for %s", getattr(task, "task_id", "?"), exc_info=True)
