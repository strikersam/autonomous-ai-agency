"""The CEO reviews delivery itself (agent/ceo_supervision.py)."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from agent import ceo_playbook, ceo_supervision as cs
from agent.agency import Agency, AgentRole, _build_ceo_prompt
from packages.config import control_overrides
from packages.config.control_registry import get_control
from services.daily_digest import build_daily_digest
from tasks.directive_dedupe import LLM_DIRECTIVE_TAG
from tasks.models import Task, TaskComment, TaskStatus
from tasks.store import TaskStore
from tasks.verification import REPORT_ONLY_TAG

NOW = time.time()


@pytest.fixture(autouse=True)
def _nothing_ordered(monkeypatch):
    monkeypatch.setattr(cs, "_ordered_at", {}, raising=False)
    monkeypatch.setattr(cs, "_LIVE_SINCE", 0.0, raising=False)


HOUR = 3600.0
CUT = "Independent verification failed. Fix these, then it will be checked again:\n- the diff is truncated, not provable"


def _task(title="T", status=TaskStatus.TODO, *, notes=(), author="agent:verifier", age_h=1.0, **fields) -> Task:
    comments = [TaskComment(author=author, body=n, created_at=NOW - HOUR) for n in notes]
    fields = {"pending_agent_run": status is TaskStatus.TODO, "updated_at": NOW - HOUR, **fields}
    return Task(owner_id="system", title=title, status=status, comments=comments,
                created_at=NOW - age_h * HOUR, **fields)


def _done(hours_ago: float) -> Task:
    return _task(status=TaskStatus.DONE, completed_at=NOW - hours_ago * HOUR)


def _make(**fields):
    return Agency._make_directive(None, **fields)


def test_it_counts_what_was_delivered_and_what_waits():
    found = cs.review([_done(2), _done(50), _done(24 * 9), _task(status=TaskStatus.FAILED),
                       _task(age_h=30), _task(age_h=3)], now=NOW)
    assert (found.done_day, found.done_week, found.failed_day, found.queued) == (1, 2, 1, 2)
    assert round(found.oldest_wait_h) == 30 and not found.stalled


def test_a_running_task_with_another_run_asked_for_does_not_wait():
    running = Task(owner_id="system", title="T", status="in_progress", pending_agent_run=True, rerun_requested=True,
                   created_at=NOW - 3600)
    found = cs.review([running], now=NOW)
    assert found.queued == 0 and not found.stalled


def test_waiting_work_without_a_finished_task_for_a_day_is_stalled():
    assert "STALLED" in " ".join(cs.facts(cs.review([_done(30), _task()], now=NOW)))
    assert not cs.review([_done(30)], now=NOW).stalled


def test_a_cause_counts_once_per_task_and_a_persons_words_do_not_count():
    tasks = [_task(notes=[CUT] * 5), _task(notes=[CUT]), _task(notes=[CUT], author="me@example.com")]
    [(cause, count, examples)] = cs.review(tasks, now=NOW).causes
    assert cause.name == "evidence is cut off" and count == 2 and len(examples) == 2


@pytest.mark.parametrize("author", ["agent_4a11b2c3d4e5", "specialist:4a11b2c3", "my-builder"])
def test_notes_of_an_agent_that_signs_with_its_bare_id_count(author):
    found = cs.review([_task(notes=[CUT], author=author, agent_id=author)], now=NOW)
    assert [count for _, count, _ in found.causes] == [1]


def test_old_notes_do_not_count():
    old = _task(notes=[CUT])
    old.comments[0].created_at = NOW - 72 * HOUR
    assert cs.review([old], now=NOW).causes == []


def test_the_goal_of_a_failed_run_is_not_taken_for_its_cause():
    note = "## Goal: stop truncated output\n**Applied steps:** 1/2\n**Failed steps:** 1\n"
    found = cs.review([_task(notes=[note])], now=NOW)
    assert found.causes == []


def test_a_refusal_behind_the_report_of_a_run_without_failed_steps_counts():
    """runtimes/adapters/internal_agent.py adds it to the report in one comment."""
    note = ("## Goal: Add a field\n**Applied steps:** 2/2\n\n"
            "Not delivered: the change failed the pre-PR checks: no changelog entry")
    [(cause, count, _)] = cs.review([_task(notes=[note])], now=NOW).causes
    assert cause.name == "the pull request checks refuse the change" and count == 1


async def test_an_old_task_finished_today_counts_on_a_board_of_any_size(monkeypatch):
    monkeypatch.setattr(cs, "_SCAN", 3)
    store = TaskStore()
    await store.create(_task(title="old", status=TaskStatus.DONE, completed_at=NOW - HOUR, age_h=900))
    for n in range(7):
        await store.create(_task(title=f"new {n}", age_h=n))
    store._mem["bad"] = {"task_id": "bad", "created_at": NOW}  # left out by the store: a short page is not the last
    monkeypatch.setattr("tasks.store.get_task_store", lambda: store)
    tasks = await cs._board()
    assert len(tasks) == len({t.task_id for t in tasks}) == 8
    assert cs.review(tasks, now=NOW).done_day == 1


def test_a_change_that_the_pull_request_checks_refuse_counts():
    note = "Not delivered: the change failed the pre-PR checks:\n- only a changelog line"
    [(cause, count, _)] = cs.review([_task(notes=[note])], now=NOW).causes
    assert cause.name == "the pull request checks refuse the change" and count == 1


@pytest.mark.parametrize("line, cause", [
    ("the evidence provided is truncated, so the edit cannot be confirmed", "evidence is cut off"),
    ("Only a clipped excerpt of agent/loop.py was shown", "evidence is cut off"),
    ("GitHub answered 403: API rate limit exceeded", "GitHub refuses requests"),
    ("web_search returned no results, so no source was read", "web research fails"),
    ("run_code failed: import of socket is not allowed", "run_code fails"),
    ("The report was never written", "the report was never written"),
    ("The agent did not write the requested report", "the report was never written"),
    ("No report file exists at docs/audit.md", "the report was never written"),
    *((line, "evidence is cut off") for line in (
        "The evidence for agent/loop.py is truncated", "The diff of docs/audit.md was cut off after 200 lines",
        "The file shown to me is truncated", "the change is cut off mid-line", "The evidence ends mid-sentence", "diff truncated (50 chars total)",
        "The provided report text is truncated", "the diff is truncated, not provable")),
    *((line, "web research fails") for line in (
        "fetch_url https://example.com returned 403", "fetch_url on https://news.ycombinator.com failed",
        "fetch_url returned an error", "web_search errored")),
    *((line, "run_code fails") for line in (
        "[run_code is not available for this step", "run_code returned an error: ImportError",
        "run_code error: ImportError", "run_code raised NameError")),
    *((line, "the report was never written") for line in (
        "The report file was not created", "The report docs/audit.md was not created", "The report does not exist",
        "The report was not found in the repository", "report missing")),
    ("The output is incomplete: two of five endpoints are missing", None),
    ("The results section is incomplete", None),
    ("The listing is incomplete, it omits tasks/store.py", None),
    ("Output truncated at 100 chars loses the id (bug in clip())", None),
    ("web_search results contradict the claim, which cannot be confirmed", None),
    ("the GitHub rate limit test is missing", None),
    # Remarks on the work itself say nothing about the agency's tools.
    ("The diagnosis in the report names the wrong file", None),
    ("I know the report is wrong: figures are invented", None),
    ("The notes in the report contradict the code", None),
    ("No tests cover the new report endpoint", None),
    ("test_truncate_text fails: assertion error", None),
    ("the CSS clipped the header", None),
    ("run_code printed the import list and all is well", None),
    ("web_search returned 5 hits, the claim has an error", None),
    ("The rate limit middleware counts twice", None)])
def test_which_cause_a_reviewers_remark_names(line, cause):
    found = cs.review([_task(notes=[f"{cs._REJECTED}\n- {line}"])], now=NOW).causes
    assert [c.name for c, _, _ in found] == ([cause] if cause else [])


def test_a_goal_of_many_lines_is_not_a_cause_either():
    note = "## Goal: Improve X\nLook at why the output is truncated\n**Applied steps:** 1/2\n**Failed steps:** 1\n"
    assert cs.review([_task(notes=[note])], now=NOW).causes == []


def test_a_repair_does_not_count_towards_its_own_cause():
    repair = _task("agency: Repair the pipeline: evidence is cut off", notes=[CUT] * 7)
    assert cs.review([repair], now=NOW).causes == []


def test_a_cause_whose_repairs_keep_failing_makes_room_for_the_next(monkeypatch):
    refused = "Not delivered: the change failed the pre-PR checks:\n- x"
    monkeypatch.setattr(ceo_playbook, "should_suppress", lambda title: "failed 3x" if "cut off" in title else None)
    directive = _repair(*(_task(notes=[refused]) for _ in range(3)), stopped=4)
    assert directive.title == "Repair the pipeline: the pull request checks refuse the change"


def test_an_open_task_that_keeps_failing_is_named():
    found = cs.review([_task("Loops", notes=[CUT] * 6), _task(status=TaskStatus.WONT_DO, notes=[CUT] * 9)], now=NOW)
    assert [(title, n) for _, title, n in found.looping] == [("Loops", 6)]


def _repair(*more, stopped=3):
    tasks = [*(_task(notes=[CUT]) for _ in range(stopped)), *more]
    return cs.repair_directive(cs.review(tasks, now=NOW), tasks, _make, now=NOW)


def test_one_repair_is_ordered_for_a_cause_that_stops_three_tasks():
    directive = _repair()
    assert directive.title == "Repair the pipeline: evidence is cut off" and directive.priority == 2
    assert "agent/judge_brief.py" in directive.instruction and "3 different tasks" in directive.instruction
    assert _repair(stopped=2) is None


def test_a_cause_this_version_has_not_shown_yet_is_not_repaired_again(monkeypatch):
    """Five repairs of 2027-01-01 chased failures from before a fix went live."""
    monkeypatch.setattr(cs, "_LIVE_SINCE", NOW - HOUR / 2)  # the notes are an hour old
    assert _repair() is None
    fresh = _task(notes=[CUT])
    fresh.comments[0].created_at = NOW - 60
    assert _repair(fresh).title == "Repair the pipeline: evidence is cut off"


REFUSED = "Not delivered: the change failed the pre-PR checks:\n- x"


def test_a_repair_that_agents_may_not_make_is_ordered_as_a_diagnosis():
    tasks = [_task(notes=[REFUSED]) for _ in range(3)]
    directive = cs.repair_directive(cs.review(tasks, now=NOW), tasks, _make, now=NOW)
    assert directive.tags == [REPORT_ONLY_TAG]
    assert "change no files" in directive.instruction and "CHANGELOG" not in directive.instruction


def test_an_order_to_change_code_names_no_file_that_agents_may_not_change():
    for cause in cs.CAUSES:
        text = cs._instruction(cause, 3, ["x"])
        refused = [path for path in cause.start.split(", ") if cs.off_limits(path)]
        assert ("change no files" in text) is bool(refused), cause.name
        assert all(Path(path).is_file() for path in cause.start.split(", ")), cause.name
    directive = _repair()
    assert REPORT_ONLY_TAG not in (directive.tags or []) and "Reproduce it first" in directive.instruction


@pytest.mark.parametrize("path, refused", [
    ("agent/tools.py", True), ("agent/pr_gate.py", True), ("agent/web_reach.py", True),
    ("packages/auth/rbac.py", True), ("agent/judge_brief.py", False), ("agent/loop.py", False)])
def test_which_files_are_off_limits(path, refused):
    assert cs.off_limits(path) is refused


def test_a_finished_diagnosis_is_named_in_the_facts():
    done = _task("agency: Repair the pipeline: web research fails", TaskStatus.DONE, source="scheduler",
                 tags=[REPORT_ONLY_TAG], completed_at=NOW - HOUR)
    assert any(done.task_id in line and "diagnosis" in line for line in cs.facts(cs.review([done], now=NOW)))


ALL = {cause.name for cause in cs.CAUSES}


@pytest.mark.parametrize("title", [
    "Fix evidence cut-off issue (13 tasks stalled)", "Fix pull request checks refusing changes (19 tasks stalled)",
    "Fix web research failures (8 tasks stalled)", "Repair the pipeline: run_code fails",
    "Resolve GitHub rate limit errors", *(f"agency: Repair the pipeline: {name}" for name in sorted(ALL))])
def test_an_order_for_the_same_repair_is_a_copy_while_it_is_handled(title):
    assert cs.restates_repair(title, ALL)
    assert not cs.restates_repair(title, set())


@pytest.mark.parametrize("title", [
    "Fix GitHub OAuth 403 on sign-in", "Fix GitHub login refused for new users", "Fix PR check failure in llm-wiki",
    "Fix web search UI: failed state has no retry button", "Fix GitHub webhook 403 in llm-wiki",
    "Fix #2301: web search returns failed state in the dashboard", "Stop web search box failing on mobile",
    "Fix run_code error message wording", "Fix evidence PDF cutting off long tables",
    "Fix reports page: 'not written yet' label", "Add a fallback for failed web search requests",
    "Fix the Telegram webhook", "Write a report on web accessibility", "Fix pull request template wording"])
def test_other_work_is_never_taken_for_a_copy(title):
    assert not cs.restates_repair(title, ALL)


WEB = f"{cs._REJECTED}\n- fetch_url returned an error"


@pytest.mark.parametrize("board, switch, kept", [
    ("failures", "true", False),
    ("open repair", "true", False),
    ("empty", "true", True),     # nothing says that this repair is needed or on its way
    ("failures", "false", True)])  # nobody else orders it then
async def test_the_models_own_copy_is_dropped_only_while_the_review_handles_it(monkeypatch, board, switch, kept):
    tasks = {"empty": [], "failures": [_task(notes=[WEB])],
             "open repair": [_task("agency: Repair the pipeline: web research fails")]}[board]
    monkeypatch.setattr("packages.config.settings.agency_delivery_review", switch)
    copy = _make(role=AgentRole.DEV, title="Fix web research failures (8 tasks stalled)", instruction="x", priority=2)
    other = _make(role=AgentRole.DEV, title="Fix GitHub OAuth 403 on sign-in", instruction="y", priority=2)
    copy.tags, other.tags = [LLM_DIRECTIVE_TAG], [LLM_DIRECTIVE_TAG]
    result, _ = await _cycle(monkeypatch, tasks, ordered=[copy, other])
    assert [d["title"] for d in result.directives] == [copy.title] * kept + [other.title]


@pytest.mark.parametrize("status, age_h, again", [
    (TaskStatus.TODO, 200, False),     # still open
    (TaskStatus.DONE, 24, False),      # give it time to work
    (TaskStatus.FAILED, 24, False),
    (TaskStatus.DONE, 80, True),       # it did not help
    (TaskStatus.FAILED, 80, True)])
def test_no_second_repair_while_one_is_open_or_recent(status, age_h, again):
    earlier = _task("agency: Repair the pipeline: evidence is cut off", status, age_h=age_h)
    assert (_repair(earlier) is not None) is again


def test_quoted_notes_are_short_and_carry_no_secret():
    secret = "ghp_" + "a1B2" * 9
    tasks = [_task(notes=[f"{cs._REJECTED}\n- the output is truncated {secret} {'x' * 900}"]) for _ in range(3)]
    text = cs.repair_directive(cs.review(tasks, now=NOW), tasks, _make, now=NOW).instruction
    assert secret not in text and "x" * 201 not in text


async def test_two_overlapping_cycles_order_one_repair(monkeypatch):
    store = TaskStore()
    for _ in range(3):
        await store.create(_task(notes=[CUT]))
    monkeypatch.setattr("tasks.store._global_store", store)
    monkeypatch.setenv("SELF_BOOTSTRAP_ENABLED", "false")
    agency, both_read, waiting = Agency(), asyncio.Event(), []

    async def assess(_state):
        waiting.append(1)
        if len(waiting) == 2:
            both_read.set()
        await both_read.wait()  # each has read the board before either one orders
        return "", []

    with patch("agent.agency._fetch_github_quick_notes", new_callable=AsyncMock, return_value=[]), \
         patch.object(agency, "_dispatch_directive") as dispatch, patch.object(agency, "_ceo_assess_llm", assess):
        await asyncio.gather(agency.run_cycle(), agency.run_cycle())
    assert dispatch.call_count == 1


async def _cycle(monkeypatch, tasks, earlier=(), ordered=()):
    store = TaskStore()
    for task in tasks:
        await store.create(task)
    monkeypatch.setattr("tasks.store._global_store", store)
    monkeypatch.setenv("SELF_BOOTSTRAP_ENABLED", "false")
    agency, seen = Agency(), {}
    agency._directives.extend(earlier)

    async def assess(state):
        seen.update(state)
        return "", list(ordered)

    with patch("agent.agency._fetch_github_quick_notes", new_callable=AsyncMock, return_value=[]), \
         patch.object(agency, "_dispatch_directive"), patch.object(agency, "_ceo_assess_llm", assess):
        result = await agency.run_cycle()
    return result, seen


async def test_a_ceo_cycle_sees_the_facts_and_orders_the_repair(monkeypatch):
    result, state = await _cycle(monkeypatch, [_task(notes=[CUT]) for _ in range(3)])
    assert [d["title"] for d in result.directives] == ["Repair the pipeline: evidence is cut off"]
    assert "3 tasks stopped in 48 h because evidence is cut off" in _build_ceo_prompt(state, 1)


async def test_an_old_repair_in_memory_does_not_block_a_new_one(monkeypatch):
    old = _make(role=AgentRole.DEV, title="Repair the pipeline: evidence is cut off", instruction="x", priority=2)
    old.status = "running"  # never updated after it was handed out
    result, _ = await _cycle(monkeypatch, [_task(notes=[CUT]) for _ in range(3)], [old])
    assert len(result.directives) == 1


async def test_the_switch_is_live(monkeypatch):
    monkeypatch.setenv("AGENCY_DELIVERY_REVIEW", "true")
    monkeypatch.setitem(control_overrides._BASE_ENV, "AGENCY_DELIVERY_REVIEW", "true")
    assert get_control("AGENCY_DELIVERY_REVIEW").live
    try:
        control_overrides.apply_overrides({"AGENCY_DELIVERY_REVIEW": "false"})
        result, state = await _cycle(monkeypatch, [_task(notes=[CUT]) for _ in range(3)])
        assert result.directives == [] and not state["delivery"] and await cs.digest_lines() == []
    finally:
        control_overrides.apply_overrides({})


async def test_a_board_that_cannot_be_read_stops_nothing(monkeypatch):
    monkeypatch.setattr(cs, "_board", AsyncMock(side_effect=RuntimeError("down")))
    assert await cs.supervise(_make) == ("", [], set()) and await cs.digest_lines() == []


@pytest.mark.parametrize("pending", [0, 60])  # the second is too long for one message
def test_the_daily_digest_carries_the_facts(tmp_path, pending):
    class Decisions:
        def list_pending(self):
            return [{"decision_id": "d" * 400, "decision_type": "t" * 400, "context_json": "{}"}] * pending

    body = build_daily_digest(decisions_store=Decisions(), workflow_orchestrator=None, workspace_root=str(tmp_path),
                              delivery=["Done: 1 in 24 h", "task_1 failed 6 times"]).markdown_body
    assert "• Done: 1 in 24 h" in body and "task\\_1 failed" in body and len(body) < 4096
