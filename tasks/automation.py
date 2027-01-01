"""Helpers that turn scheduler and playbook activity into real tasks."""

from __future__ import annotations

import logging
import re
import time

from tasks.improvement_throttle import _OPEN
from tasks.models import TaskStatus, _coerce_ts
from tasks.models import Task, TaskPriority
from tasks.service import TaskWorkflowService
from tasks.store import TaskStore, get_task_store


log = logging.getLogger("qwen-proxy")

_STALE_AFTER_SECONDS = 7 * 24 * 3600


def _still_open(open_tasks: list[Task]) -> str | None:
    """Why this run waits: an earlier task of the schedule is not finished yet.

    One that nobody touched for a week no longer holds the schedule up.
    """
    for task in open_tasks:
        if time.time() - (_coerce_ts(task.updated_at) or 0) < _STALE_AFTER_SECONDS:
            return f"its earlier task {task.task_id} is still {task.status.value}"
    return None


def _priority(tags: list[str]) -> TaskPriority:
    """The task priority for the agency's own rank: failing tests are 1 and security is 2.

    The rank was only a tag, so every scheduled task ran as "medium" (2026-12-31). The other
    ranks stay medium: a low task would never run while new medium ones keep coming.
    """
    ranks = [int(t.removeprefix("priority-")) for t in tags if re.fullmatch(r"priority-\d{1,3}", str(t))]
    return TaskPriority.HIGH if ranks and 1 <= min(ranks) <= 2 else TaskPriority.MEDIUM


def other_run_of_same_schedule(task: Task, other: Task) -> bool:
    """Two runs of one recurring schedule share their title and are still separate work."""
    return bool(task.source == other.source == "scheduler"
                and task.source_run_id and task.source_run_id == other.source_run_id)


class TaskAutomationService:
    """Creates tasks from scheduler and playbook runs using one workflow."""

    def __init__(
        self,
        *,
        store: TaskStore | None = None,
        workflow: TaskWorkflowService | None = None,
        owner_id: str = "system",
    ) -> None:
        self.store = store or get_task_store()
        self.workflow = workflow or TaskWorkflowService(store=self.store)
        self.owner_id = owner_id

    async def handle_scheduled_job(self, job) -> Task | None:
        # Job tags (including "company:{id}" and "specialist-family:{family}")
        # are forwarded into the Task so _select_agent can route to the
        # right specialist.
        job_tags = list(getattr(job, "tags", []) or [])
        if await self._discard_if_company_gone(job, job_tags):
            return None
        last, still_open = [], []
        if "run-once" not in job_tags:
            last = await self.store.list_of_schedule(job.job_id, limit=1)
            still_open = await self.store.list_of_schedule(job.job_id, statuses=_OPEN)
        from tasks.directive_dedupe import duplicate_reason, issue_unit_reason
        from tasks.improvement_throttle import skip_reason
        reason = (await skip_reason(self.store, job.name, job_tags)
                  or await duplicate_reason(self.store, job.name, job_tags)
                  or await issue_unit_reason(self.store, job_tags)
                  or _still_open(still_open))
        if reason:
            log.info("Scheduler: not creating a task for %s (%s): %s",
                     getattr(job, "job_id", "?"), job.name, reason)
            return None

        task = Task(
            owner_id=self.owner_id,
            title=job.name,
            description=("One-time job." if "run-once" in job_tags
                         else f"Scheduled job fired from cron `{job.cron}`."),
            prompt=job.instruction,
            agent_id=getattr(job, "agent_id", None),
            runtime_id=getattr(job, "runtime_id", None),
            model_preference=getattr(job, "model", None),
            task_type=getattr(job, "task_type", "scheduled"),
            requires_approval=getattr(job, "requires_approval", False),
            tags=job_tags,
            status=getattr(job, "initial_status", None) or getattr(job, "status", None) or TaskStatus.TODO,
            source="scheduler",
            priority=_priority(job_tags),
            # The store keeps one task per source_id. Naming the previous run lets the schedule
            # go on, and two runs starting at the same moment still make one task.
            source_id=f"{job.job_id}@{last[0].task_id}" if last else job.job_id,
            source_run_id=job.job_id,
            # The job's description is the why: for a CEO directive it is
            # "[role] directive title". Carried as the task's goal.
            goal=(getattr(job, "description", None) or None),
        )
        return await self.workflow.create_task(task, actor=f"scheduler:{job.job_id}")

    @staticmethod
    async def _discard_if_company_gone(job, job_tags: list[str]) -> bool:
        """Skip a job whose company was deleted, and reap that company's schedules.

        Self heals a schedule that survived the delete (rehydrated from the
        durable store, or created by a directive racing the delete).
        """
        from services.company_cleanup import (
            company_id_from_tags, company_is_gone, purge_company_schedules,
        )

        cid = company_id_from_tags(job_tags)
        if not cid or not await company_is_gone(cid):
            return False
        log.warning("Scheduler: job %s (%s) belongs to deleted company %s; not firing, removing its schedules",
                    getattr(job, "job_id", "?"), getattr(job, "name", "?"), cid)
        try:
            await purge_company_schedules(cid)
        except Exception:  # noqa: BLE001 - the periodic reaper retries
            log.exception("Scheduler: could not purge schedules of deleted company %s", cid)
        return True

    async def create_playbook_task(
        self,
        *,
        owner_id: str,
        playbook_id: str,
        run_id: str,
        playbook_name: str,
        step_id: int,
        instruction: str,
        agent_id: str | None = None,
        model: str | None = None,
        runtime_id: str | None = None,
        tags: list[str] | None = None,
    ) -> Task:
        task = Task(
            owner_id=owner_id,
            title=f"{playbook_name} · Step {step_id}",
            description=f"Playbook step {step_id} created from playbook {playbook_name}.",
            prompt=instruction,
            agent_id=agent_id,
            runtime_id=runtime_id,
            model_preference=model,
            task_type="scheduled",
            tags=list(tags or []),
            source="playbook",
            source_id=playbook_id,
            source_run_id=run_id,
        )
        return await self.workflow.create_task(task, actor=f"playbook:{playbook_id}")
