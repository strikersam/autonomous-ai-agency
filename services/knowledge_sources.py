"""services/knowledge_sources.py — keep the Sources tab and the docs in step.

Two gaps this closes:

* Repo docs seeded into the wiki (``services.knowledge_base``) never appeared
  under Sources, so Sources and its "Processed" count only ever showed what a
  person had uploaded by hand. ``sync_repo_source`` registers each repo doc as
  a processed source that links to its wiki page.
* An ingested source was summarised and then left in the ``sources``
  collection, which no agent reads. ``index_source`` turns a processed source
  into a wiki page (``source-<id>``), so task recall and the knowledge map see
  it like any other doc.

Everything here is best-effort: a failure is logged by the caller, never raised
into a request or startup.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

log = logging.getLogger("qwen-proxy")

_SUMMARY_CHARS = 320
_EXCERPT_CHARS = 6000
_INDEX_LIMIT = 200


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def summarise_markdown(content: str) -> str:
    """First prose paragraph of a markdown file, clipped. No LLM call."""
    para: list[str] = []
    for line in (content or "").splitlines():
        text = line.strip()
        if not text:
            if para:
                break
            continue
        if text.startswith(("#", ">", "|", "```", "---", "<!--")):
            if para:
                break
            continue
        para.append(text)
    summary = " ".join(para)
    return summary if len(summary) <= _SUMMARY_CHARS else summary[:_SUMMARY_CHARS] + "…"


async def sync_repo_source(db, path: str, title: str, content: str, digest: str, wiki_slug: str) -> str:
    """Create or refresh the source row for one repo doc. Returns the outcome."""
    existing = await db.sources.find_one({"source_path": path}, {"content_hash": 1})
    if existing and existing.get("content_hash") == digest:
        return "unchanged"
    fields = {
        "title": title, "type": "repo", "url": None, "status": "processed",
        "summary": summarise_markdown(content), "raw_content": content[:100000],
        "content_hash": digest, "wiki_slug": wiki_slug, "source_path": path,
        "updated_at": _now(),
    }
    if existing:
        await db.sources.update_one({"source_path": path}, {"$set": fields})
        return "updated"
    await db.sources.insert_one({**fields, "created_at": _now(), "created_by": "system:repo-sync"})
    return "created"


def source_slug(source_id: str) -> str:
    """Wiki slug of the page made from an ingested source."""
    return f"source-{source_id}"


def render_source_markdown(source: dict) -> str:
    """Wiki page body for an ingested source: summary first, then an excerpt."""
    parts = [f"# {source.get('title') or 'Untitled source'}"]
    if source.get("url"):
        parts.append(f"Source: {source['url']}")
    parts.append(f"## Summary\n{(source.get('summary') or '').strip() or 'No summary.'}")
    raw = (source.get("raw_content") or "").strip()
    if raw:
        clipped = raw if len(raw) <= _EXCERPT_CHARS else raw[:_EXCERPT_CHARS] + "\n\n…(truncated)"
        parts.append(f"## Excerpt\n{clipped}")
    return "\n\n".join(parts)


async def index_source(db, source: dict, source_id: str) -> bool:
    """Write the wiki page for one processed source. True when newly written."""
    if source.get("status") != "processed" or source.get("type") == "repo":
        return False
    slug = source_slug(source_id)
    if await db.wiki_pages.find_one({"slug": slug}, {"slug": 1}):
        return False
    content = render_source_markdown(source)
    now = _now()
    await db.wiki_pages.insert_one({
        "title": source.get("title") or "Untitled source", "slug": slug,
        "content": content, "word_count": len(content.split()),
        "tags": ["source", source.get("type") or "text"], "source_count": 1,
        "source_id": source_id, "created_at": now, "updated_at": now,
        "created_by": source.get("created_by") or "system:source-index",
    })
    await db.sources.update_one({"_id": source["_id"]}, {"$set": {"wiki_slug": slug}})
    return True


async def index_ingested_sources(db, limit: int = _INDEX_LIMIT) -> int:
    """Give every processed source that has no wiki page yet its page."""
    indexed = 0
    async for source in db.sources.find({"status": "processed"}).sort("created_at", -1).limit(limit):
        if source.get("wiki_slug"):
            continue
        try:
            if await index_source(db, source, str(source["_id"])):
                indexed += 1
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the rest
            log.warning("Source index: %s failed: %s", source.get("_id"), exc)
    return indexed
