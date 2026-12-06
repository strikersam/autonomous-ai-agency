"""services/knowledge_graph.py — the platform-wide knowledge map.

The Knowledge screen's Graph tab used to show only a company's graph, so the
repo docs, finished tasks without a company, and ingested sources that make up
most of the knowledge base were invisible there. This builds a node-link view
of all of it from the wiki and the sources collection:

* a ``doc`` node per wiki page (``task`` for an agent's finished-task page,
  ``source`` for a page made from an ingested source);
* an ``agent`` hub per agent that wrote pages, and a ``tag`` hub per topic tag
  shared by at least two pages;
* edges page→hub, and page→root when a page has no hub.

Read-only; no LLM call.
"""

from __future__ import annotations

from collections import Counter

from pydantic import BaseModel, Field

_PAGE_LIMIT = 150
_TAG_HUBS = 12
# Tags every page of a kind carries: hubs for them would connect everything.
_STRUCTURAL_TAGS = {"agent-output", "repo-doc", "no-recall", "source", "general"}
ROOT_ID = "root"


class KnowledgeGraphNode(BaseModel):
    id: str
    label: str
    type: str = Field(description="root, agent, tag, doc, task or source")
    slug: str | None = Field(default=None, description="Wiki slug, for nodes that open a page")


class KnowledgeGraphEdge(BaseModel):
    source: str
    target: str


class KnowledgeGraphResponse(BaseModel):
    nodes: list[KnowledgeGraphNode]
    edges: list[KnowledgeGraphEdge]
    counts: dict[str, int]


def _page_type(tags: list[str]) -> str:
    if "agent-output" in tags:
        return "task"
    if "source" in tags:
        return "source"
    return "doc"


def build_graph(pages: list[dict]) -> KnowledgeGraphResponse:
    """Pure: wiki pages (slug, title, tags) -> knowledge map."""
    nodes = [KnowledgeGraphNode(id=ROOT_ID, label="Knowledge base", type="root")]
    edges: list[KnowledgeGraphEdge] = []
    tag_use = Counter(
        t for p in pages for t in set(p.get("tags") or [])
        if t not in _STRUCTURAL_TAGS and not t.startswith("agent:")
    )
    topic_tags = {t for t, n in tag_use.most_common(_TAG_HUBS) if n >= 2}
    agents = sorted({t[6:] for p in pages for t in (p.get("tags") or []) if t.startswith("agent:")})
    for agent in agents:
        nodes.append(KnowledgeGraphNode(id=f"agent:{agent}", label=agent, type="agent"))
        edges.append(KnowledgeGraphEdge(source=ROOT_ID, target=f"agent:{agent}"))
    for tag in sorted(topic_tags):
        nodes.append(KnowledgeGraphNode(id=f"tag:{tag}", label=f"#{tag}", type="tag"))
        edges.append(KnowledgeGraphEdge(source=ROOT_ID, target=f"tag:{tag}"))
    for page in pages:
        slug = page.get("slug")
        if not slug:
            continue
        tags = page.get("tags") or []
        node_id = f"page:{slug}"
        nodes.append(KnowledgeGraphNode(id=node_id, label=page.get("title") or slug,
                                        type=_page_type(tags), slug=slug))
        hubs = [f"agent:{t[6:]}" for t in tags if t.startswith("agent:")]
        hubs += [f"tag:{t}" for t in tags if t in topic_tags]
        for hub in hubs or [ROOT_ID]:
            edges.append(KnowledgeGraphEdge(source=hub, target=node_id))
    counts = Counter(n.type for n in nodes if n.type != "root")
    return KnowledgeGraphResponse(nodes=nodes, edges=edges, counts=dict(counts))


async def load_knowledge_graph(db, limit: int = _PAGE_LIMIT) -> KnowledgeGraphResponse:
    """Knowledge map of the most recently updated wiki pages."""
    cursor = db.wiki_pages.find({}, {"_id": 0, "slug": 1, "title": 1, "tags": 1}).sort("updated_at", -1).limit(limit)
    return build_graph([p async for p in cursor])
