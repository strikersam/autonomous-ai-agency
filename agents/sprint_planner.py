"""agents/sprint_planner.py — the agency plans, tracks and closes its own weekly sprint.

The board had a sprint view, but only a person could make a sprint, put tasks in it or end
it (operator, 2026-12-31). Every ten minutes the dispatcher runs one cycle:

* each active sprint's progress is counted from its tasks;
* a sprint of the agency's own that is over is closed with a short review, and its
  unfinished tasks move to the next one;
* when no sprint is active, a new week starts with the tasks the Delivery Manager puts first
  (``agents/sprint_team.py``), as many as earlier sprints finished (plus a fifth);
* when everything in the sprint is finished early, more tasks are added.

Within one priority, tasks of a sprint run first (``TaskStore.list_pending``). Starting and
closing happen only while full autonomy is on, and never next to a sprint a person started.
A task that is running is never touched: it joins the next sprint once it stops.
"""
from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from agents import sprint_store, sprint_team
from agents.agile_sprints import AgileManager, AgileSprint, SprintStatus, StoryStatus, UserStory
from tasks.models import Task, TaskStatus
from tasks.store import TaskStore

log = logging.getLogger("qwen-proxy")

ACTOR = "agent:delivery-manager"
SPRINT_DAYS = 7
_POINTS = 3            # for a task nobody estimated
_FIRST_CAPACITY = 30   # about ten tasks, until a finished sprint shows the real pace
_MIN_CAPACITY, _MAX_CAPACITY = 15, 120
_EVERY_S = 600.0
_SCAN = 200
_OPEN = (TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.IN_REVIEW, TaskStatus.BLOCKED,
         TaskStatus.NEEDS_CLARIFICATION)
_STORY_STATUS = {TaskStatus.DONE: StoryStatus.DONE, TaskStatus.IN_PROGRESS: StoryStatus.IN_PROGRESS,
                 TaskStatus.IN_REVIEW: StoryStatus.IN_PROGRESS}

_last_run: float | None = None


async def tick(store: TaskStore) -> None:
    """Run a cycle at most every ten minutes, the first one ten minutes after the start. Never raises."""
    global _last_run
    now = time.monotonic()
    if _last_run is None:
        _last_run = now
    if now - _last_run < _EVERY_S:
        return
    _last_run = now
    try:
        await run_cycle(store)
    except Exception:
        log.exception("Sprint planner: cycle failed")


async def run_cycle(store: TaskStore, *, now: datetime | None = None) -> None:
    """One cycle; see the module description."""
    from agents.agile_api import _get_mgr
    from tasks.independent_verifier import full_autonomy

    now, mgr = now or datetime.now(timezone.utc), _get_mgr()
    async with sprint_store.lock:
        if not await sprint_store.refresh(mgr):
            return  # a sprint may be running that cannot be seen now
        members = await _members(store)
        left: dict[str, list[Task]] = {}
        for sprint in mgr.active_sprints():
            left[sprint.sprint_id] = await _count(store, sprint, members.get(sprint.sprint_id, []))
            sprint.standup = sprint_team.standup(sprint, left[sprint.sprint_id], now)
        if left:
            await sprint_team.record_work(sprint_team.SCRUM_MASTER)
        if full_autonomy():
            await _plan(store, mgr, members, left, now)
        for sprint in mgr.active_sprints():
            await sprint_store.save(sprint)


async def _members(store: TaskStore) -> dict[str, list[Task]]:
    """The unfinished tasks per sprint, as the tasks say; a person may have added one."""
    found: dict[str, list[Task]] = {}
    for status in _OPEN:
        for task in await store.list_all(status=status, limit=_SCAN, include_log=False):
            if task.sprint_id:
                found.setdefault(task.sprint_id, []).append(task)
    return found


def _points(task: Task) -> int:
    return task.story_points if task.story_points is not None else _POINTS


def _put(sprint: AgileSprint, task: Task) -> None:
    status = _STORY_STATUS.get(task.status, StoryStatus.TODO)
    story = sprint.get_story(task.task_id)
    if story is None:
        sprint.add_story(UserStory(story_id=task.task_id, title=task.title, story_points=_points(task),
                                   status=status, assignee=task.agent_id))
        return
    story.title, story.story_points, story.status, story.assignee = task.title, _points(task), status, task.agent_id


async def _count(store: TaskStore, sprint: AgileSprint, members: list[Task]) -> list[Task]:
    """Bring *sprint* in line with its tasks; returns the unfinished ones.

    A task that was closed as Won't Do, deleted or taken out of the sprint no longer counts.
    """
    tasks = {t.task_id: t for t in members}
    for story in sprint.stories:
        if story.story_id.startswith("task_") and story.story_id not in tasks:
            task = await store.get(story.story_id)
            if task is None or task.sprint_id != sprint.sprint_id or task.status is TaskStatus.WONT_DO:
                sprint.remove_story(story.story_id)
            else:
                tasks[task.task_id] = task
    for task in tasks.values():
        _put(sprint, task)
    return [t for t in tasks.values() if t.status in _OPEN]


def _left_over(mgr: AgileManager, members: dict[str, list[Task]]) -> list[Task]:
    """Unfinished tasks of sprints that are over, without those running right now."""
    over = {s.sprint_id for s in mgr._sprints.values()
            if s.status in (SprintStatus.COMPLETED, SprintStatus.CANCELLED)}
    return [t for sprint_id in over for t in members.get(sprint_id, []) if not _runs(t)]


def _runs(task: Task) -> bool:
    return task.status is TaskStatus.IN_PROGRESS and not task.pending_agent_run


async def _plan(store: TaskStore, mgr: AgileManager, members: dict[str, list[Task]],
                left: dict[str, list[Task]], now: datetime) -> None:
    active = mgr.active_sprints()
    own = next((s for s in active if s.automatic), None)
    if own is not None and own.end_date is not None and now >= own.end_date:
        _close(own, left[own.sprint_id])
        await sprint_store.save(own)
        active.remove(own)
        own = None
    carried = _left_over(mgr, members)
    if own is not None:
        for task in carried:
            await _assign(store, task, own)
        if not carried and not left[own.sprint_id] and own.end_date - now > timedelta(days=1):
            await _fill(store, mgr, own, [])
    elif not active:
        await _start(store, mgr, carried, now)


def _close(sprint: AgileSprint, unfinished: list[Task]) -> None:
    stories, done = sprint.stories, [s for s in sprint.stories if s.status is StoryStatus.DONE]
    waiting = {t.task_id for t in unfinished}
    if done:
        sprint.add_retro_note(went_well=(f"{len(done)} of {len(stories)} tasks finished "
                                         f"({sprint.completed_points} of {sprint.total_points} points)"))
    else:
        sprint.add_retro_note(went_poorly=f"None of the {len(stories)} tasks was finished")
    for story in stories:
        if story.status is not StoryStatus.DONE and story.story_id not in waiting:
            sprint.add_retro_note(went_poorly=f"Failed: {story.title}")
    if unfinished:
        sprint.add_action_item(f"{len(unfinished)} unfinished tasks move to the next sprint")
    sprint.complete()
    log.info("Sprint planner: closed %s with %d of %d tasks finished", sprint.name, len(done), len(stories))


def _capacity(mgr: AgileManager) -> int:
    past = [s._historical_velocity[-1] for s in mgr._sprints.values()
            if s.automatic and s.status is SprintStatus.COMPLETED and s._historical_velocity]
    if not past:
        return _FIRST_CAPACITY
    recent = past[-3:]
    return min(max(math.ceil(sum(recent) / len(recent) * 1.2), _MIN_CAPACITY), _MAX_CAPACITY)


async def _start(store: TaskStore, mgr: AgileManager, carried: list[Task], now: datetime) -> None:
    sprint = AgileSprint(sprint_id=f"week-{now:%Y%m%d}", name=f"Week of {now.day} {now:%B %Y}", automatic=True)
    if sprint.sprint_id in mgr._sprints:
        return  # a person closed today's sprint: the next one starts tomorrow
    await _fill(store, mgr, sprint, carried)
    if not sprint.story_count:
        return
    sprint.start(duration_days=SPRINT_DAYS)
    sprint.start_date, sprint.end_date = now, now + timedelta(days=SPRINT_DAYS)
    first = "; ".join(s.title for s in sprint.stories[:3])
    sprint.goal = f"Finish {sprint.story_count} tasks, first: {first}"[:1000]
    mgr._sprints[sprint.sprint_id] = sprint
    log.info("Sprint planner: started %s with %d tasks (%d points)", sprint.name, sprint.story_count,
             sprint.total_points)


async def _fill(store: TaskStore, mgr: AgileManager, sprint: AgileSprint, carried: list[Task]) -> None:
    """Add *carried* and then the tasks that would run next, up to the capacity."""
    running = {s.sprint_id for s in mgr._sprints.values() if s.status in (SprintStatus.ACTIVE, SprintStatus.PLANNING)}
    ids = {t.task_id for t in carried}
    queued = [t for t in await store.list_pending(limit=_SCAN)
              if t.task_id not in ids and t.sprint_id not in running
              and not (t.requires_approval and not t.execution_approved)]
    room = _capacity(mgr) - sum(_points(t) for t in carried)
    queued, specialists = await sprint_team.order(queued) if room > 0 else ([], {})
    room = _capacity(mgr)
    for task in [*carried, *queued]:
        if room <= 0:
            break
        if _points(task) <= room and await _assign(store, task, sprint, specialists.get(task.task_id)):
            room -= _points(task)


async def _assign(store: TaskStore, seen: Task, sprint: AgileSprint, specialist: str | None = None) -> bool:
    """Put the task in *sprint* unless it changed or was finished meanwhile."""
    task, version = await store.get_with_version(seen.task_id)
    if task is None or task.status not in _OPEN or task.sprint_id != seen.sprint_id or _runs(task):
        return False
    task.sprint_id = sprint.sprint_id
    if specialist and sprint_team.may_reassign(task):
        task.agent_id = specialist
    task.add_log(f"Planned for the sprint {sprint.name}", event_type="sprint_planned", actor=ACTOR,
                 task_status=task.status)
    if not await store.update_if(task, version):
        return False
    _put(sprint, task)
    return True


def pace(sprint: AgileSprint, now: datetime | None = None) -> str | None:
    """Health of a running sprint from the time used and the work done; None when it has no dates.

    ``SprintMetrics.health`` compares with earlier sprints, which a sprint never carries, so
    each one was "off track" from its first minute.
    """
    if sprint.status is not SprintStatus.ACTIVE or not (sprint.start_date and sprint.end_date):
        return None
    if not sprint.total_points:
        return "on_track"
    now = now or datetime.now(timezone.utc)
    used = (now - sprint.start_date) / max(sprint.end_date - sprint.start_date, timedelta(seconds=1))
    done = sprint.completed_points / sprint.total_points
    if done >= 1:
        return "complete"
    behind = min(used, 1.0) - done
    return "on_track" if behind <= 0.15 else "at_risk" if behind <= 0.35 else "off_track"


def summary(sprint: Any) -> dict[str, list[str]]:
    """The review of a closed sprint, for the board."""
    retro = sprint.retrospective
    return {"went_well": list(retro.went_well), "went_poorly": list(retro.went_poorly)[:10],
            "action_items": list(retro.action_items)}
