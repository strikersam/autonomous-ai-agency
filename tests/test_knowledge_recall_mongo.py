"""Knowledge recall's $text query against a real MongoDB (CI runs mongo:7).

Skipped when MONGO_URL is unset; a set but unreachable MONGO_URL fails, so CI
cannot go green without running it. Proves the query shape (text search,
textScore projection and sort) and the company scoping, which mocks cannot.
"""
from __future__ import annotations

import os
import uuid

import pytest

import backend.server as server
import services.knowledge_base as kb

_URL = os.environ.get("MONGO_URL", "").strip()

# requires_db: SKIP_DB_TESTS=1 (set by the pre-push hook when no MongoDB answers) skips it
# locally. Other test modules setdefault MONGO_URL at import, so the skipif alone does not
# fire on a machine with no MongoDB; CI never sets SKIP_DB_TESTS, so the test still runs there.
pytestmark = [pytest.mark.requires_db,
              pytest.mark.skipif(not _URL, reason="MONGO_URL is not set; runs in CI (mongo:7 service)")]


@pytest.fixture
async def mongo_db(monkeypatch):
    from motor.motor_asyncio import AsyncIOMotorClient

    client = AsyncIOMotorClient(_URL, serverSelectionTimeoutMS=3000)
    db = client[f"kb_recall_{uuid.uuid4().hex[:10]}"]
    await db.wiki_pages.create_index([("title", "text"), ("content", "text")])
    monkeypatch.setattr(server, "get_db", lambda: db)
    yield db
    await client.drop_database(db.name)
    client.close()


async def test_text_recall_ranks_and_scopes_pages(mongo_db) -> None:
    await mongo_db.wiki_pages.insert_many([
        {"slug": "runbook", "title": "Deploy runbook", "content": "deploy the backend with deploy-backend", "tags": []},
        {"slug": "task-a", "title": "Deploy for company A", "content": "deploy notes", "tags": [], "company_id": "A"},
        {"slug": "task-b", "title": "Deploy for company B", "content": "deploy secrets of B", "tags": [], "company_id": "B"},
        {"slug": "graph", "title": "Deploy graph report", "content": "deploy deploy deploy", "tags": ["no-recall"]},
        {"slug": "self", "title": "Deploy self", "content": "deploy", "tags": [], "company_id": "A"},
    ])
    pages = await kb._relevant_pages("how do I deploy the backend", "A", "self")
    slugs = [p["slug"] for p in pages]
    assert slugs[0] == "runbook"
    assert set(slugs) == {"runbook", "task-a"}

    unscoped = await kb._relevant_pages("deploy", None, None)
    assert {p["slug"] for p in unscoped} == {"runbook"}
