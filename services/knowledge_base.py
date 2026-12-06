"""services/knowledge_base.py — keep the knowledge base filled and make agents read it.

Three jobs, all best-effort (a failure is logged, never raised):

* ``seed_repo_docs`` imports the repo's own rules and learnings (CLAUDE.md,
  learnings, the code-graph report, ...) as wiki pages, and refreshes a page
  whenever its file changed, so every deploy brings the knowledge base up to
  date with the repo.
* ``backfill_finished_tasks`` records tasks that finished before
  ``tasks.knowledge_capture`` existed (or while it failed).
* ``with_knowledge_base`` appends the wiki pages and company knowledge most
  relevant to a task to the agent's instruction. Without it the knowledge base
  was write-only: nothing a person or an agent recorded there reached the
  next task.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("qwen-proxy")

_REPO_ROOT = Path(__file__).resolve().parent.parent
# (path relative to the repo root, title, extra tags). Each file must also be
# copied into the image by Dockerfile.backend, or it is skipped in production.
SEED_DOCS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("CLAUDE.md", "Operating rules for every agent (CLAUDE.md)", ("rules",)),
    ("AGENTS.md", "Codebase map, risky modules and ops runbook (AGENTS.md)", ("runbook",)),
    (".claude/state/learnings.md", "Session learnings", ("learnings",)),
    ("docs/reference/repo-reference.md", "Architecture and repo reference", ("architecture",)),
    ("graphify-out/GRAPH_REPORT.md", "Code knowledge graph report", ("graph", "no-recall")),
)
# Pages tagged no-recall are for people to browse, not for task context: the
# graph report is thousands of lines and would crowd out everything else.
_NO_RECALL = "no-recall"
_RECALL_PAGES = 3
_RECALL_ITEMS = 3
_SNIPPET_CHARS = 700
_BACKFILL_LIMIT = 200


def _slug_for(path: str) -> str:
    return "repo-" + re.sub(r"[^a-z0-9]+", "-", path.lower()).strip("-")


async def _upsert_doc(db, path: str, title: str, tags: tuple[str, ...]) -> str:
    """Create or refresh one repo doc page. Returns created/updated/unchanged/missing."""
    file = _REPO_ROOT / path
    if not file.is_file():
        return "missing"
    content = await asyncio.to_thread(file.read_text, encoding="utf-8", errors="replace")
    digest = hashlib.sha256(content.encode()).hexdigest()
    slug = _slug_for(path)
    from services.knowledge_sources import sync_repo_source

    # The Sources tab shows each repo doc too; kept separate from the page so a
    # deploy that predates the source rows still back-fills them.
    await sync_repo_source(db, path, title, content, digest, slug)
    existing = await db.wiki_pages.find_one({"slug": slug}, {"content_hash": 1})
    if existing and existing.get("content_hash") == digest:
        return "unchanged"
    now = datetime.now(timezone.utc).isoformat()
    fields = {
        "title": title, "content": content, "content_hash": digest,
        "word_count": len(content.split()), "tags": ["repo-doc", *tags],
        "source_path": path, "source_count": 1, "updated_at": now,
    }
    if existing:
        await db.wiki_pages.update_one({"slug": slug}, {"$set": fields})
        return "updated"
    await db.wiki_pages.insert_one({
        **fields, "slug": slug, "created_at": now, "created_by": "system:repo-sync",
    })
    return "created"


async def seed_repo_docs() -> dict[str, int]:
    """Import or refresh every SEED_DOCS file. Returns a count per outcome."""
    from backend.server import get_db

    counts: dict[str, int] = {}
    db = get_db()
    for path, title, tags in SEED_DOCS:
        try:
            outcome = await _upsert_doc(db, path, title, tags)
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the rest
            log.warning("Knowledge seed: %s failed: %s", path, exc)
            outcome = "failed"
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


async def backfill_finished_tasks(limit: int = _BACKFILL_LIMIT) -> int:
    """Record the most recent DONE tasks that have no knowledge page yet."""
    from tasks.knowledge_capture import record_task_knowledge
    from tasks.models import TaskStatus
    from tasks.store import get_task_store

    tasks = await get_task_store().list_all(status=TaskStatus.DONE, limit=limit, include_log=False)
    recorded = 0
    for task in tasks:
        if await record_task_knowledge(task):
            recorded += 1
    return recorded


async def seed_knowledge_base() -> None:
    """Startup job: refresh repo docs, index ingested sources, backfill finished tasks."""
    try:
        from backend.server import get_db
        from services.knowledge_sources import index_ingested_sources

        counts = await seed_repo_docs()
        indexed = await index_ingested_sources(get_db())
        backfilled = await backfill_finished_tasks()
        log.info("Knowledge base seeded: repo docs %s, %d source(s) indexed, %d finished task(s) backfilled",
                 counts, indexed, backfilled)
    except Exception as exc:  # noqa: BLE001 - startup must not fail on this
        log.warning("Knowledge base seeding skipped: %s", exc)


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]{3,}", (text or "").lower())}


def _snippet(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= _SNIPPET_CHARS else text[:_SNIPPET_CHARS] + "…"


def _page_filter(query: str, company_id: str | None, exclude_slug: str | None) -> dict:
    """Pages a task may see: unscoped pages plus its own company's, never another's.

    Task pages carry the task's company_id; without this a task for one company
    would be handed another company's past work. ``None`` also matches pages
    with no company_id field (repo docs, pages written by hand).
    """
    scope = [None, company_id] if company_id else [None]
    return {
        "$text": {"$search": query},
        "tags": {"$ne": _NO_RECALL},
        "slug": {"$ne": exclude_slug},
        "company_id": {"$in": scope},
    }


async def _relevant_pages(query: str, company_id: str | None, exclude_slug: str | None) -> list[dict]:
    from backend.server import get_db

    cursor = get_db().wiki_pages.find(
        _page_filter(query, company_id, exclude_slug),
        {"score": {"$meta": "textScore"}, "title": 1, "slug": 1, "content": 1},
    ).sort([("score", {"$meta": "textScore"})]).limit(_RECALL_PAGES)
    return [p async for p in cursor]


async def _relevant_company_items(query: str, company_id: str) -> list:
    from services.company_graph_store import get_company_graph_store

    items = await get_company_graph_store().search_knowledge(company_id=company_id, limit=50)
    wanted = _tokens(query)
    scored = [(len(wanted & _tokens(f"{i.title} {i.content}")), i) for i in items if i.is_active]
    scored = [s for s in scored if s[0] > 0]
    scored.sort(key=lambda s: s[0], reverse=True)
    return [i for _, i in scored[:_RECALL_ITEMS]]


async def build_knowledge_block(query: str, company_id: str | None = None,
                                exclude_slug: str | None = None) -> str:
    """Markdown block of the knowledge most relevant to ``query``; empty when none."""
    lines: list[str] = []
    try:
        for page in await _relevant_pages(query, company_id, exclude_slug):
            lines.append(f"- [doc] {page.get('title')}: {_snippet(page.get('content', ''))}")
    except Exception as exc:  # noqa: BLE001 - no text index (SQLite) or DB down
        log.debug("Knowledge recall: wiki search unavailable: %s", exc)
    if company_id:
        try:
            for item in await _relevant_company_items(query, company_id):
                lines.append(f"- [company] {item.title}: {_snippet(item.content)}")
        except Exception as exc:  # noqa: BLE001
            log.debug("Knowledge recall: company knowledge unavailable: %s", exc)
    if not lines:
        return ""
    return "Knowledge base (relevant docs and past work; verify before relying on it):\n" + "\n".join(lines)


async def with_knowledge_base(instruction: str, query: str, company_id: str | None = None,
                              exclude_slug: str | None = None) -> str:
    """Append the relevant knowledge block to an agent instruction."""
    block = await build_knowledge_block(query, company_id, exclude_slug)
    return f"{instruction}\n\n{block}" if block else instruction
