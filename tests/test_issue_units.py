"""An open issue is worked on once, item by item, and never while pull requests pile up."""
from __future__ import annotations

import time

import pytest

from agent import agency as ag
from agent.agency import Agency, AgentDirective, AgentRole
from tasks import pr_backlog
from tasks.automation import TaskAutomationService
from tasks.directive_dedupe import LLM_DIRECTIVE_TAG
from tasks.issue_units import issue_units, unit_instruction
from tasks.models import Task, TaskStatus
from tasks.store import TaskStore

BODY = """Weekly ecosystem scan. Research only, no code changed.

## Shortlist (2 items)

### 1. Streaming drops tool calls
- **Touches:** `handlers/a.py`

### 2. Abandoned streams are not counted
- **Touches:** `chat_handlers.py`

## Discarded
- something else
"""


def _issue(number: int = 2301, body: str = BODY, labels=("routine-backlog",), who: str = "OWNER") -> dict:
    return {"number": number, "title": "Routine backlog", "body": body, "labels": list(labels),
            "author_association": who}


def test_a_backlog_is_split_into_its_items():
    units = issue_units(_issue())
    assert [(u.tag, u.title) for u in units] == [
        ("issue:2301/1", "Streaming drops tool calls"), ("issue:2301/2", "Abandoned streams are not counted")]
    assert "chat_handlers.py" in units[1].text and "something else" not in units[1].text
    text = unit_instruction(units[0])
    assert "> - **Touches:** `handlers/a.py`" in text and "Research only" not in text


@pytest.mark.parametrize("issue, length", [
    (_issue(labels=("bug",)), len(BODY)),
    (_issue(body="no items"), 8),
    (_issue(who="NONE", body="x" * 900), 300),  # a stranger's text is not passed on in full
])
def test_other_issues_stay_whole(issue, length):
    (unit,) = issue_units(issue)
    assert unit.tag == "issue:2301" and len(unit.text) == length


@pytest.fixture
def board(monkeypatch):
    store = TaskStore()
    monkeypatch.setattr("tasks.store.get_task_store", lambda: store)

    async def fetch():
        return [_issue(), _issue(2400, "Broken login", ("bug",))]
    monkeypatch.setattr(ag, "_fetch_github_quick_notes", fetch)
    return store


async def _put(store, tag, status=TaskStatus.TODO, age: float = 0) -> None:
    task = Task(owner_id="system", title="x", tags=["agency", tag], status=status)
    await store.create(task)
    store._mem[task.task_id]["updated_at"] = time.time() - age


async def _next(agency) -> str | None:
    found = await agency._handle_quick_notes()
    return found[0].tags[0] if found else None


async def test_each_piece_is_queued_once_and_then_the_next(board):
    agency = Agency()
    assert await _next(agency) == "issue:2301/1"
    await _put(board, "issue:2301/1")
    assert await _next(agency) == "issue:2301/2"
    await _put(board, "issue:2301/2", TaskStatus.DONE, age=3600)
    assert await _next(agency) == "issue:2400"
    await _put(board, "issue:2400", TaskStatus.FAILED, age=3600)
    assert await _next(agency) is None  # a restart queues nothing again


async def test_a_piece_is_tried_again_after_a_week(board):
    await _put(board, "issue:2301/1", TaskStatus.DONE, age=8 * 24 * 3600)
    assert await _next(Agency()) == "issue:2301/1"


async def test_the_scheduler_does_not_queue_a_piece_twice(board):
    class Job:
        job_id, name, cron, instruction = "j1", "agency: issue #2301 item 1", "* * * * *", "do"
        tags = ["agency", "issue:2301/1", "run-once"]
    service = TaskAutomationService(store=board)
    first = await service.handle_scheduled_job(Job())
    assert first is not None and "issue:2301/1" in first.tags
    Job.job_id = "j2"
    assert await service.handle_scheduled_job(Job()) is None


def _directive(title: str, *, priority: int = 5, tags=(LLM_DIRECTIVE_TAG,)) -> AgentDirective:
    directive = AgentDirective(title, AgentRole.DEV, title, "do it", priority=priority)
    directive.tags = list(tags)
    return directive


async def _cycle(monkeypatch, directives, *, full: bool = False) -> list[str]:
    from agent import ceo_playbook

    agency, sent = Agency(), []

    async def nothing(*_a):
        return []

    async def text():
        return ""

    async def assess(_state):
        return "ok", directives

    async def capacity():
        return full
    monkeypatch.setenv("SELF_BOOTSTRAP_ENABLED", "false")
    monkeypatch.setattr(ceo_playbook, "learning_context", text)
    monkeypatch.setattr(ceo_playbook, "should_suppress", lambda title: None)
    monkeypatch.setattr(pr_backlog, "at_capacity", capacity)
    monkeypatch.setattr(agency, "_company_directives", nothing)
    monkeypatch.setattr(agency, "_ceo_assess_llm", assess)
    monkeypatch.setattr(agency, "_dispatch_directive", lambda d: sent.append(d.title))
    await agency.run_cycle()
    return sent


async def test_the_model_cannot_queue_a_listed_issue_a_second_time(board, monkeypatch):
    sent = await _cycle(monkeypatch, [_directive("Review issue #2301 and document it"), _directive("Fix issue #23"),
                                      _directive("Speed up the router"),
                                      _directive("Fix the failing test from #2301", priority=1)])
    assert sent == ["issue #2301 item 1: Streaming drops tool calls", "Fix issue #23", "Speed up the router",
                    "Fix the failing test from #2301"]


async def test_only_urgent_work_and_reports_go_out_while_pull_requests_pile_up(board, monkeypatch):
    work = [_directive("Speed up the router"), _directive("Fix failing tests", priority=1),
            _directive("Health: Shop", tags=("report-only",))]
    assert await _cycle(monkeypatch, work, full=True) == ["Fix failing tests", "Health: Shop"]


@pytest.mark.parametrize("limit, found, full", [("2", 2, True), ("3", 2, False), ("0", 9, False), ("bad", 5, True)])
async def test_the_limit_is_a_live_control(monkeypatch, limit, found, full):
    from packages.config import settings

    async def count(_repo, _token):
        return found
    monkeypatch.setattr(ag, "_gh_repo", lambda: "acme/shop")
    monkeypatch.setattr(ag, "_gh_token", lambda: "t")
    monkeypatch.setattr(pr_backlog, "_open_agency_prs", count)
    monkeypatch.setattr(settings, "agency_max_open_prs_raw", limit)
    assert await pr_backlog.at_capacity() is full


async def test_an_unreadable_count_does_not_stop_the_agency(monkeypatch):
    async def count(_repo, _token):
        raise pr_backlog.httpx.ConnectError("down")
    monkeypatch.setattr(ag, "_gh_repo", lambda: "acme/shop")
    monkeypatch.setattr(ag, "_gh_token", lambda: "t")
    monkeypatch.setattr(pr_backlog, "_open_agency_prs", count)
    assert await pr_backlog.at_capacity() is False


async def test_only_pull_requests_the_agency_can_move_count(monkeypatch):
    def pr(ref, draft=False, *labels):
        return {"head": {"ref": ref}, "draft": draft, "labels": [{"name": n} for n in labels],
                "created_at": "2027-01-14T08:00:00Z"}
    monkeypatch.setattr(pr_backlog.time, "time", lambda: 1_800_000_000.0)  # 2027-01-15T08:00Z
    prs = [{**pr("agent/old"), "created_at": "2027-01-11T08:00:00Z"}, pr("agent/a"), pr("agent/b", True), pr("agent/c", False, "needs-human"), pr("claude/d")]
    transport = pr_backlog.httpx.MockTransport(lambda _r: pr_backlog.httpx.Response(200, json=prs))
    real = pr_backlog.httpx.AsyncClient
    monkeypatch.setattr(pr_backlog.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))
    assert await pr_backlog._open_agency_prs("acme/shop", "t") == 1


@pytest.mark.parametrize("change, ships", [
    (lambda t: None, False),
    (lambda t: t.add_log("go", event_type="review_autopilot_build", actor="agent:verifier"), True),
    (lambda t: t.add_log("go", event_type="x", actor="owner@example.com"), True),
    (lambda t: t.tags.append("manual"), True),
    (lambda t: t.tags.remove("research"), True),
])
def test_an_idea_only_ships_code_once_it_may_be_built(change, ships):
    from tasks.service import _ships_code

    task = Task(owner_id="system", title="Idea", task_type="portfolio_initiative", source="portfolio",
                tags=["portfolio", "next", "research"])
    change(task)
    assert _ships_code(task, task.task_type) is ships
