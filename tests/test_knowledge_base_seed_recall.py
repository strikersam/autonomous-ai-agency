"""The knowledge base must be filled from the repo and read back into tasks.

Regression: the knowledge base was write-only. Repo rules and learnings never
reached it, tasks finished before capture existed were never recorded, and no
agent instruction ever included anything stored there.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import backend.server as server
import services.knowledge_base as kb
from models.company_graph import KnowledgeItem

_ROOT = Path(__file__).resolve().parent.parent


class _Cursor:
    def __init__(self, docs):
        self._docs = docs

    def sort(self, *_a, **_k):
        return self

    def limit(self, *_a):
        return self

    def __aiter__(self):
        async def gen():
            for d in self._docs:
                yield d
        return gen()


@pytest.fixture
def db(monkeypatch):
    fake = MagicMock()
    fake.wiki_pages.find_one = AsyncMock(return_value=None)
    fake.wiki_pages.insert_one = AsyncMock()
    fake.wiki_pages.update_one = AsyncMock()
    fake.sources.find_one = AsyncMock(return_value=None)
    fake.sources.insert_one = AsyncMock()
    fake.sources.update_one = AsyncMock()
    monkeypatch.setattr(server, "get_db", lambda: fake)
    return fake


async def test_seed_creates_then_skips_unchanged_then_refreshes(db, tmp_path, monkeypatch) -> None:
    (tmp_path / "RULES.md").write_text("rule one")
    monkeypatch.setattr(kb, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(kb, "SEED_DOCS", (("RULES.md", "Rules", ("rules",)), ("GONE.md", "Gone", ())))

    assert await kb.seed_repo_docs() == {"created": 1, "missing": 1}
    page = db.wiki_pages.insert_one.await_args.args[0]
    assert page["slug"] == "repo-rules-md" and "repo-doc" in page["tags"]

    db.wiki_pages.find_one = AsyncMock(return_value={"content_hash": page["content_hash"]})
    assert (await kb.seed_repo_docs())["unchanged"] == 1

    (tmp_path / "RULES.md").write_text("rule two")
    assert (await kb.seed_repo_docs())["updated"] == 1
    assert db.wiki_pages.update_one.await_args.args[1]["$set"]["content"] == "rule two"


def test_every_seed_doc_exists_and_ships_in_the_image() -> None:
    dockerfile = (_ROOT / "Dockerfile.backend").read_text()
    for path, _title, _tags in kb.SEED_DOCS:
        assert (_ROOT / path).is_file(), path
        assert path in dockerfile, f"{path} is not copied into the backend image"


async def test_backfill_records_done_tasks(monkeypatch) -> None:
    store = MagicMock(list_all=AsyncMock(return_value=["t1", "t2"]))
    monkeypatch.setattr("tasks.store.get_task_store", lambda: store)
    monkeypatch.setattr("tasks.knowledge_capture.record_task_knowledge", AsyncMock(side_effect=[True, False]))
    assert await kb.backfill_finished_tasks() == 1


async def test_recall_appends_docs_and_company_knowledge(db, monkeypatch) -> None:
    db.wiki_pages.find = MagicMock(return_value=_Cursor([{"title": "Deploy runbook", "content": "Run deploy-backend.yml"}]))
    items = [
        KnowledgeItem(company_id="c1", title="Pricing page shipped", knowledge_type="learning", content="pricing at /pricing"),
        KnowledgeItem(company_id="c1", title="Unrelated", knowledge_type="learning", content="zebra"),
    ]
    store = MagicMock(search_knowledge=AsyncMock(return_value=items))
    monkeypatch.setattr("services.company_graph_store.get_company_graph_store", lambda: store)

    out = await kb.with_knowledge_base("Do the task", "update the pricing page", company_id="c1", exclude_slug="task-x")
    assert out.startswith("Do the task\n\nKnowledge base")
    assert "[doc] Deploy runbook" in out and "[company] Pricing page shipped" in out
    assert "Unrelated" not in out
    query = db.wiki_pages.find.call_args.args[0]
    assert query["slug"] == {"$ne": "task-x"} and query["tags"] == {"$ne": "no-recall"}
    assert query["company_id"] == {"$in": [None, "c1"]}


def test_unscoped_task_sees_only_unscoped_pages() -> None:
    assert kb._page_filter("q", None, None)["company_id"] == {"$in": [None]}


async def test_recall_is_a_no_op_when_the_store_fails(db) -> None:
    db.wiki_pages.find = MagicMock(side_effect=RuntimeError("no text index"))
    assert await kb.with_knowledge_base("Do the task", "anything") == "Do the task"


def test_task_execution_reads_the_knowledge_base() -> None:
    src = (_ROOT / "tasks" / "service.py").read_text()
    assert "spec.instruction = await with_knowledge_base(" in src


def test_startup_schedules_the_seed() -> None:
    src = (_ROOT / "backend" / "server.py").read_text()
    assert "create_task(seed_knowledge_base())" in src
    assert "add_done_callback(_BACKGROUND_STARTUP_TASKS.discard)" in src
