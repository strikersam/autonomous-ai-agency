"""runtimes/sandbox_wait.py — what a runtime returns when a task's sandbox was lost.

A result and not an exception: after an exception the router hands the task to the next
runtime, which could run it on the app's own server.
"""
from __future__ import annotations

import logging

from agent.run_resume import OUTAGE
from runtimes.base import TaskResult, TaskSpec
from services.sandbox_loss import SandboxLost

log = logging.getLogger("qwen-proxy")


async def waiting_result(runtime_id: str, spec: TaskSpec, lost: SandboxLost) -> TaskResult:
    """An unfinished run whose saved steps the next one goes on from (``tasks/outage.py``)."""
    done = 0
    if lost.progress is not None:
        done = len(lost.progress.done)
        try:
            await lost.progress.sandbox_lost()
        except Exception:  # noqa: BLE001 - the steps were saved as they finished
            log.warning("Could not note the lost sandbox of task %s", spec.task_id, exc_info=True)
    log.warning("Task %s stops until a sandbox is available: %s", spec.task_id, lost)
    return TaskResult(
        runtime_id=runtime_id, task_id=spec.task_id, success=False, output=str(lost),
        metadata={"interrupted": OUTAGE, "sandbox_lost": str(lost), "steps_done": done},
    )
