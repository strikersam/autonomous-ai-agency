"""agents/sprint_store.py — sprints survive a restart.

``AgileManager`` keeps sprints in memory, so every deploy emptied the board. Each sprint is
one document in the shared database (``packages/storage/state_persistence.py``, which the
``AGENCY_STATE_PERSISTENCE_ENABLED`` control switches off). Without a database sprints stay
in memory, as before.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from agents.agile_sprints import AgileManager, AgileSprint, Retrospective, SprintStatus, StoryStatus, UserStory

log = logging.getLogger("qwen-proxy")

COLLECTION = "agile_sprints"
_KEEP = 60  # sprints read back: more than a year of weekly ones

# Held while a sprint is read, changed and saved, so the planner and a person do not undo each other.
lock = asyncio.Lock()


def _collection() -> Any | None:
    from packages.storage.state_persistence import collection

    return collection(COLLECTION)


def to_doc(sprint: AgileSprint) -> dict[str, Any]:
    """The stored form of *sprint*."""
    retro = sprint.retrospective
    return {
        "key": sprint.sprint_id, "name": sprint.name, "goal": sprint.goal, "status": sprint.status.value,
        "automatic": sprint.automatic, "standup": list(sprint.standup), "committed_points": sprint.committed_points,
        "start_date": sprint.start_date.isoformat() if sprint.start_date else None,
        "end_date": sprint.end_date.isoformat() if sprint.end_date else None,
        "velocity": list(sprint._historical_velocity),
        "stories": [{"story_id": s.story_id, "title": s.title, "description": s.description,
                     "story_points": s.story_points, "status": s.status.value, "assignee": s.assignee}
                    for s in sprint.stories],
        "retrospective": {"went_well": retro.went_well, "went_poorly": retro.went_poorly,
                          "action_items": retro.action_items},
        "saved_at": datetime.now(timezone.utc).isoformat(),
    }


def from_doc(doc: dict[str, Any]) -> AgileSprint:
    """The sprint stored in *doc*."""
    def when(value: str | None) -> datetime | None:
        return datetime.fromisoformat(value) if value else None

    sprint = AgileSprint(
        sprint_id=doc["key"], name=doc["name"], goal=doc.get("goal") or "", status=SprintStatus(doc["status"]),
        start_date=when(doc.get("start_date")), end_date=when(doc.get("end_date")),
        committed_points=doc.get("committed_points"), automatic=bool(doc.get("automatic")),
        standup=list(doc.get("standup") or []),
        retrospective=Retrospective(**(doc.get("retrospective") or {})))
    sprint._historical_velocity = [int(v) for v in doc.get("velocity") or []]
    for story in doc.get("stories") or []:
        sprint.add_story(UserStory(**{**story, "status": StoryStatus(story["status"])}))
    return sprint


def _content(sprint: AgileSprint) -> dict[str, Any]:
    return {key: value for key, value in to_doc(sprint).items() if key != "saved_at"}


async def refresh(mgr: AgileManager) -> bool:
    """Read the stored sprints into *mgr*. False when there is a database but it could not be read.

    A sprint changed in memory only (by the ``agentic-agile`` skill, or when a save failed) is
    stored instead of being replaced by its older copy.
    """
    col = _collection()
    if col is None:
        return True
    try:
        docs = await col.find({}).sort("saved_at", -1).limit(_KEEP).to_list(length=_KEEP)
    except Exception as exc:  # noqa: BLE001 - the sprints in memory are still there
        log.warning("Sprints: could not read the stored ones: %s", exc)
        return False
    unsaved = {s.sprint_id for s in list(mgr._sprints.values()) if _content(s) != s._stored}
    for sprint_id in unsaved:
        await save(mgr._sprints[sprint_id])
    for doc in docs:
        try:
            if doc["key"] not in unsaved:
                sprint = from_doc(doc)
                sprint._stored = _content(sprint)
                mgr._sprints[doc["key"]] = sprint
        except Exception as exc:  # noqa: BLE001 - one odd record must not hide the others
            log.warning("Sprints: skipped an unreadable record: %s", exc)
    return True


async def save(sprint: AgileSprint) -> None:
    """Store *sprint*. A failure is logged: it then lives in memory until the next save."""
    col = _collection()
    if col is None:
        return
    try:
        content = _content(sprint)
        await col.update_one({"key": sprint.sprint_id}, {"$set": to_doc(sprint)}, upsert=True)
        sprint._stored = content
    except Exception as exc:  # noqa: BLE001 - never break the caller
        log.warning("Sprints: could not save %s: %s", sprint.sprint_id, exc)
