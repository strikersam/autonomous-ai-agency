"""Tell the operator that finished, verified work is held for their approval.

The gate before a run sends its own message with Approve/Reject buttons
(``TaskExecutionCoordinator._notify_execution_gate``). Those buttons start a
run, so this notice for work that has already run carries none.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("qwen-proxy")


def notify_if_held(task: Any) -> None:
    """Send one Telegram notice if *task* is held for approval. Best effort: never raises.

    Call it after the task is saved: a worker that lost its lease drops its result,
    and must not announce it.
    """
    from tasks.models import TaskStatus
    from tasks.verification import HIGH_RISK_TAG

    if task.status != TaskStatus.IN_REVIEW or HIGH_RISK_TAG not in (task.tags or []):
        return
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
