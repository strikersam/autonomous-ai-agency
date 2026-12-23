"""tasks/knowledge_capture.py — record finished agent work in the knowledge base.

Before this module nothing an agent did reached the Knowledge screen: wiki
pages and company knowledge items were written only by a person clicking
"New doc" or by an SEO audit. Every task that reaches DONE now leaves a wiki
page (Docs tab), an activity entry (Activity tab) and, when the task belongs
to a company, a knowledge item (the Company Graph's knowledge ring).

Capture is best-effort and idempotent: one page per task, keyed by slug
``task-<task_id>``. A failure is logged and never reaches the task pipeline.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from tasks.models import Task, TaskStatus, discussion

log = logging.getLogger("qwen-proxy")

_MAX_SECTION_CHARS = 6000
# Task ids already captured in this process, so a DONE task saved again
# (a comment, a touch) costs no database round trip.
_captured: set[str] = set()


def task_slug(task: Task) -> str:
    """Wiki slug for a task's knowledge page."""
    return f"task-{task.task_id}"


def _clip(text: str) -> str:
    text = (text or "").strip()
    return text if len(text) <= _MAX_SECTION_CHARS else text[:_MAX_SECTION_CHARS] + "\n\n…(truncated)"


def _outcome(task: Task) -> str:
    """The agent's own report: the last comment not written by a person."""
    for comment in reversed(discussion(task)):
        author = str(comment.author or "")
        if author.startswith(("agent:", "runtime:", "system")):
            return comment.body or ""
    return ""


def _verification_lines(task: Task) -> list[str]:
    v = task.verification
    if v is None:
        return ["No independent verification recorded."]
    lines = [f"Verdict: **{v.verdict}** by {v.verifier}"]
    lines += [f"- checked: {c}" for c in v.checked[:10]]
    lines += [f"- evidence: {e}" for e in v.evidence[:10]]
    if v.notes:
        lines.append(_clip(v.notes))
    return lines


def render_task_markdown(task: Task) -> str:
    """Markdown body for a finished task's knowledge page."""
    meta = [
        f"- Task: `{task.task_id}`",
        f"- Agent: {task.agent_id or 'unassigned'}",
        f"- Model: {task.last_model_used or 'unknown'}",
        f"- Type: {task.task_type}",
    ]
    if task.company_id:
        meta.append(f"- Company: `{task.company_id}`")
    parts = [f"# {task.title}", "\n".join(meta)]
    if task.goal:
        parts.append(f"## Goal\n{_clip(task.goal)}")
    if task.description:
        parts.append(f"## Brief\n{_clip(task.description)}")
    outcome = _outcome(task)
    parts.append(f"## Outcome\n{_clip(outcome) if outcome else 'The agent left no report.'}")
    parts.append("## Verification\n" + "\n".join(_verification_lines(task)))
    return "\n\n".join(parts)


def _tags(task: Task) -> list[str]:
    tags = ["agent-output", task.task_type or "general"]
    if task.agent_id:
        tags.append(f"agent:{task.agent_id}")
    return tags


async def _page_exists(task: Task) -> bool:
    from backend.server import get_db

    return bool(await get_db().wiki_pages.find_one({"slug": task_slug(task)}))


async def _write_wiki_page(task: Task, content: str) -> None:
    """Insert the task's wiki page, the marker that capture is complete."""
    from backend.server import get_db

    slug = task_slug(task)
    now = datetime.now(timezone.utc).isoformat()
    await get_db().wiki_pages.insert_one({
        "title": task.title,
        "slug": slug,
        "content": content,
        "word_count": len(content.split()),
        "tags": _tags(task),
        "source_count": 0,
        "created_at": now,
        "updated_at": now,
        "created_by": f"agent:{task.agent_id}" if task.agent_id else "agent",
        "task_id": task.task_id,
        "company_id": task.company_id,
    })


async def _write_company_knowledge(task: Task, content: str) -> None:
    from models.company_graph import KnowledgeItem
    from services.company_graph_store import get_company_graph_store

    await get_company_graph_store().create_knowledge_item(KnowledgeItem(
        company_id=task.company_id,
        title=task.title,
        knowledge_type="learning",
        content=content,
        tags=[*_tags(task), f"task:{task.task_id}"],
        source="agent_task",
        author=task.agent_id,
    ))


async def record_task_knowledge(task: Task) -> bool:
    """Record a DONE task in the knowledge base. Returns True when newly written."""
    if task.status is not TaskStatus.DONE or task.task_id in _captured:
        return False
    try:
        if await _page_exists(task):
            _captured.add(task.task_id)
            return False
        content = render_task_markdown(task)
        # The wiki page is written last: it is the "already captured" marker,
        # so a failure in an earlier step leaves the task to be retried on its
        # next save instead of dropping the company item or activity for good.
        if task.company_id:
            await _write_company_knowledge(task, content)
        from backend.server import log_activity

        await log_activity(
            "agent_knowledge",
            f"Recorded finished task: {task.title}",
            meta={"task_id": task.task_id, "agent_id": task.agent_id, "slug": task_slug(task)},
        )
        await _write_wiki_page(task, content)
        _captured.add(task.task_id)
        return True
    except Exception as exc:  # noqa: BLE001 - capture must never break a task save
        log.warning("Knowledge capture skipped for task %s: %s", task.task_id, exc)
        return False
