"""Finished agent work must reach the knowledge base.

Regression: wiki pages and company knowledge items were written only by a
person or an SEO audit, so the Knowledge screen stayed empty however much the
agents did. And KnowledgeItem had no company_id, so even the SEO items were
invisible to the Company Graph, which filters knowledge by company.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

import backend.server as server
import tasks.knowledge_capture as kc
from models.company_graph import KnowledgeItem
from tasks.models import Task, TaskComment, TaskStatus
from tasks.store import TaskStore


@pytest.fixture
def db(monkeypatch):
    fake = MagicMock()
    fake.wiki_pages.find_one = AsyncMock(return_value=None)
    fake.wiki_pages.insert_one = AsyncMock()
    monkeypatch.setattr(server, "get_db", lambda: fake)
    monkeypatch.setattr(server, "log_activity", AsyncMock())
    monkeypatch.setattr(kc, "_captured", set())
    return fake


def _task(**kw) -> Task:
    task = Task(owner_id="u1", title="Ship the pricing page", agent_id="dev", **kw)
    task.comments.append(TaskComment(author="agent:dev", body="Built and deployed /pricing."))
    return task


async def test_done_task_writes_wiki_page_and_activity(db) -> None:
    task = _task(status=TaskStatus.DONE)
    assert await kc.record_task_knowledge(task) is True
    page = db.wiki_pages.insert_one.await_args.args[0]
    assert page["slug"] == f"task-{task.task_id}"
    assert "Built and deployed /pricing." in page["content"]
    assert "agent-output" in page["tags"]
    server.log_activity.assert_awaited_once()


async def test_capture_is_idempotent_and_skips_unfinished(db) -> None:
    assert await kc.record_task_knowledge(_task(status=TaskStatus.IN_PROGRESS)) is False
    task = _task(status=TaskStatus.DONE)
    await kc.record_task_knowledge(task)
    await kc.record_task_knowledge(task)
    assert db.wiki_pages.insert_one.await_count == 1


async def test_existing_page_is_not_duplicated(db) -> None:
    db.wiki_pages.find_one = AsyncMock(return_value={"slug": "x"})
    assert await kc.record_task_knowledge(_task(status=TaskStatus.DONE)) is False
    db.wiki_pages.insert_one.assert_not_awaited()


async def test_company_task_adds_scoped_knowledge_item(db, monkeypatch) -> None:
    store = MagicMock(create_knowledge_item=AsyncMock())
    monkeypatch.setattr("services.company_graph_store.get_company_graph_store", lambda: store)
    await kc.record_task_knowledge(_task(status=TaskStatus.DONE, company_id="c1"))
    item = store.create_knowledge_item.await_args.args[0]
    assert item.company_id == "c1"
    assert item.knowledge_type == "learning"


async def test_db_failure_never_breaks_the_save(db) -> None:
    db.wiki_pages.insert_one = AsyncMock(side_effect=RuntimeError("db down"))
    assert await kc.record_task_knowledge(_task(status=TaskStatus.DONE)) is False


async def test_store_update_triggers_capture(db) -> None:
    store = TaskStore.__new__(TaskStore)
    store._mode, store._mem = "memory", {}
    await store.update(_task(status=TaskStatus.DONE))
    db.wiki_pages.insert_one.assert_awaited_once()


def test_knowledge_item_accepts_company_id_and_legacy_rows() -> None:
    assert KnowledgeItem(company_id="c1", title="t", knowledge_type="learning", content="x").company_id == "c1"
    assert KnowledgeItem(title="t", knowledge_type="learning", content="x").company_id is None


async def test_failed_company_write_is_retried_not_lost(db, monkeypatch) -> None:
    store = MagicMock(create_knowledge_item=AsyncMock(side_effect=[RuntimeError("down"), None]))
    monkeypatch.setattr("services.company_graph_store.get_company_graph_store", lambda: store)
    task = _task(status=TaskStatus.DONE, company_id="c1")
    assert await kc.record_task_knowledge(task) is False
    db.wiki_pages.insert_one.assert_not_awaited()
    assert await kc.record_task_knowledge(task) is True
    assert store.create_knowledge_item.await_count == 2
    db.wiki_pages.insert_one.assert_awaited_once()
