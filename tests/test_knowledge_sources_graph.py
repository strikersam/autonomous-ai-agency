"""Sources, the Processed count and the Graph tab must show the whole knowledge base.

Regression: repo docs and finished tasks reached the wiki, but the Sources tab
listed only hand-uploaded sources, an ingested source never became a doc any
agent could recall, and the Graph tab drew only a company's graph, so most of
the knowledge base appeared nowhere outside the Docs list.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from bson import ObjectId

import backend.server as server
import services.knowledge_base as kb
import services.knowledge_sources as ks
from services.knowledge_graph import build_graph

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
    for coll in (fake.wiki_pages, fake.sources):
        coll.find_one = AsyncMock(return_value=None)
        coll.insert_one = AsyncMock()
        coll.update_one = AsyncMock()
        coll.delete_one = AsyncMock()
    monkeypatch.setattr(server, "get_db", lambda: fake)
    return fake


async def test_seeded_repo_doc_is_a_processed_source_linked_to_its_page(db, tmp_path, monkeypatch) -> None:
    (tmp_path / "RULES.md").write_text("# Rules\n\nAgents must verify their work.\n\n## More\nx")
    monkeypatch.setattr(kb, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(kb, "SEED_DOCS", (("RULES.md", "Rules", ()),))
    await kb.seed_repo_docs()
    src = db.sources.insert_one.await_args.args[0]
    assert src["status"] == "processed" and src["type"] == "repo"
    assert src["wiki_slug"] == "repo-rules-md"
    assert src["summary"] == "Agents must verify their work."


async def test_unchanged_repo_source_is_not_rewritten(db) -> None:
    db.sources.find_one = AsyncMock(return_value={"content_hash": "h"})
    assert await ks.sync_repo_source(db, "A.md", "A", "x", "h", "repo-a-md") == "unchanged"
    db.sources.insert_one.assert_not_awaited()


async def test_processed_source_becomes_a_recallable_page(db) -> None:
    oid = ObjectId()
    source = {"_id": oid, "title": "Pricing research", "status": "processed", "type": "url",
              "url": "https://example.com", "summary": "Competitors charge $20.", "raw_content": "body"}
    assert await ks.index_source(db, source, str(oid)) is True
    page = db.wiki_pages.insert_one.await_args.args[0]
    assert page["slug"] == f"source-{oid}" and "source" in page["tags"]
    assert "Competitors charge $20." in page["content"] and "body" in page["content"]
    assert db.sources.update_one.await_args.args == ({"_id": oid}, {"$set": {"wiki_slug": f"source-{oid}"}})


async def test_failed_and_repo_sources_are_not_indexed(db) -> None:
    assert await ks.index_source(db, {"_id": 1, "status": "failed"}, "1") is False
    assert await ks.index_source(db, {"_id": 1, "status": "processed", "type": "repo"}, "1") is False
    db.wiki_pages.insert_one.assert_not_awaited()


async def test_backfill_indexes_only_unlinked_sources(db) -> None:
    db.sources.find = MagicMock(return_value=_Cursor([
        {"_id": ObjectId(), "status": "processed", "type": "text", "title": "a"},
        {"_id": ObjectId(), "status": "processed", "type": "text", "title": "b", "wiki_slug": "source-x"},
    ]))
    assert await ks.index_ingested_sources(db) == 1


def test_graph_links_pages_to_agents_and_shared_topics() -> None:
    graph = build_graph([
        {"slug": "task-1", "title": "Ship pricing", "tags": ["agent-output", "seo", "agent:dev"]},
        {"slug": "task-2", "title": "Fix pricing", "tags": ["agent-output", "seo", "agent:dev"]},
        {"slug": "repo-claude-md", "title": "Rules", "tags": ["repo-doc", "rules"]},
        {"slug": "source-9", "title": "Research", "tags": ["source", "url"]},
    ])
    types = {n.id: n.type for n in graph.nodes}
    assert types["page:task-1"] == "task" and types["page:repo-claude-md"] == "doc"
    assert types["page:source-9"] == "source" and types["agent:dev"] == "agent"
    assert "tag:seo" in types and "tag:rules" not in types  # a topic needs two pages
    edges = {(e.source, e.target) for e in graph.edges}
    assert ("agent:dev", "page:task-1") in edges and ("tag:seo", "page:task-2") in edges
    assert ("root", "page:repo-claude-md") in edges
    assert graph.counts == {"agent": 1, "tag": 1, "task": 2, "doc": 1, "source": 1}


def test_knowledge_graph_endpoint_requires_auth_and_returns_the_map(client, monkeypatch) -> None:
    assert client.get("/api/knowledge/graph").status_code == 401
    fake = MagicMock()
    fake.wiki_pages.find = MagicMock(return_value=_Cursor([{"slug": "a", "title": "A", "tags": []}]))
    monkeypatch.setattr(server, "get_db", lambda: fake)
    app = server.app
    app.dependency_overrides[server.get_current_user] = lambda: {"_id": "u1"}
    try:
        body = client.get("/api/knowledge/graph").json()
    finally:
        app.dependency_overrides.pop(server.get_current_user, None)
    assert [n["id"] for n in body["nodes"]] == ["root", "page:a"]
    assert body["edges"] == [{"source": "root", "target": "page:a"}]


def test_ingest_indexes_and_delete_removes_the_page() -> None:
    src = (_ROOT / "backend" / "server.py").read_text()
    assert "await _index_ingested_source(source_id," in src
    assert "await get_db().wiki_pages.delete_one({\"slug\": source_slug(source_id)})" in src
