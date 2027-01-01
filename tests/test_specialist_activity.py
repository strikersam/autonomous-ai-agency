"""The company page shows when a specialist really worked (services/specialist_activity.py)."""
from __future__ import annotations

import agents.store as agent_store_module
import tasks.store as task_store_module
from agents.store import AgentDefinition, AgentStore
from models.company_graph import Specialist
from services.specialist_activity import with_activity
from tasks.models import Task, TaskStatus
from tasks.store import TaskStore


async def test_activity_comes_from_the_tasks_a_specialist_did(monkeypatch):
    agents, tasks = AgentStore(), TaskStore()
    monkeypatch.setattr(agent_store_module, "_store", agents)
    monkeypatch.setattr(task_store_module, "get_task_store", lambda: tasks)
    worked = Specialist(id="s1", name="SEO", family="seo")
    never = Specialist(id="s2", name="QA", family="qa", status="busy")
    agent = AgentDefinition(agent_id="specialist:s1", owner_id="c1", name="SEO")
    agent.last_used_at = 1_767_000_000.0
    await agents.create(agent)
    for status in (TaskStatus.DONE, TaskStatus.DONE, TaskStatus.IN_PROGRESS):
        await tasks.create(Task(owner_id="u", title="t", agent_id="specialist:s1", status=status))

    first, second = await with_activity([worked, never])

    assert (first.success_count, first.status, first.last_activity.timestamp()) == (2, "busy", 1_767_000_000.0)
    assert (second.success_count, second.status, second.last_activity) == (0, "available", None)
