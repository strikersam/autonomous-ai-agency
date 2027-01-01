"""The CEO supervises delivery itself (agent/ceo_supervision.py)."""
from __future__ import annotations

import time
from unittest.mock import AsyncMock, patch

import pytest

from agent import ceo_supervision as cs
from agent.agency import Agency, _build_ceo_prompt
from packages.config import control_overrides
from packages.config.control_registry import get_control
from services.daily_digest import build_daily_digest
from tasks.models import Task, TaskComment, TaskStatus
from tasks.store import TaskStore

NOW = time.time()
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


def test_waiting_work_without_a_finished_task_for_a_day_is_stalled():
    assert "STALLED" in " ".join(cs.facts(cs.review([_done(30), _task()], now=NOW)))
    assert not cs.review([_done(30)], now=NOW).stalled


def test_a_cause_counts_once_per_task_and_a_persons_words_do_not_count():
    tasks = [_task(notes=[CUT] * 5), _task(notes=[CUT]), _task(notes=[CUT], author="me@example.com")]
    [(cause, count, examples)] = cs.review(tasks, now=NOW).causes
    assert cause.name == "evidence is cut off" and count == 2 and len(examples) == 2


def test_old_notes_do_not_count():
    old = _task(notes=[CUT])
    old.comments[0].created_at = NOW - 72 * HOUR
    assert cs.review([old], now=NOW).causes == []


def test_the_goal_of_a_failed_run_is_not_taken_for_its_cause():
    note = "## Goal: stop truncated output\n**Applied steps:** 1/2\n**Failed steps:** 1\n"
    found = cs.review([_task(notes=[note])], now=NOW)
    assert found.causes == []


def test_a_change_that_the_pull_request_checks_refuse_counts():
    note = "Not delivered: the change failed the pre-PR checks:\n- only a changelog line"
    [(cause, count, _)] = cs.review([_task(notes=[note])], now=NOW).causes
    assert cause.name == "the pull request checks refuse the change" and count == 1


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
    tasks = [_task(notes=[f"{cs._REJECTED}\n- truncated {secret} {'x' * 900}"]) for _ in range(3)]
    text = cs.repair_directive(cs.review(tasks, now=NOW), tasks, _make, now=NOW).instruction
    assert secret not in text and "x" * 201 not in text


async def _cycle(monkeypatch, tasks):
    store = TaskStore()
    for task in tasks:
        await store.create(task)
    monkeypatch.setattr("tasks.store._global_store", store)
    monkeypatch.setenv("SELF_BOOTSTRAP_ENABLED", "false")
    agency, seen = Agency(), {}

    async def assess(state):
        seen.update(state)
        return "", []

    with patch("agent.agency._fetch_github_quick_notes", new_callable=AsyncMock, return_value=[]), \
         patch.object(agency, "_dispatch_directive"), patch.object(agency, "_ceo_assess_llm", assess):
        result = await agency.run_cycle()
    return result, seen


async def test_a_ceo_cycle_sees_the_facts_and_orders_the_repair(monkeypatch):
    result, state = await _cycle(monkeypatch, [_task(notes=[CUT]) for _ in range(3)])
    assert [d["title"] for d in result.directives] == ["Repair the pipeline: evidence is cut off"]
    assert "3 tasks stopped in 48 h because evidence is cut off" in _build_ceo_prompt(state, 1)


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
    assert await cs.supervise(_make) == ("", []) and await cs.digest_lines() == []


@pytest.mark.parametrize("pending", [0, 60])  # the second is too long for one message
def test_the_daily_digest_carries_the_facts(tmp_path, pending):
    class Decisions:
        def list_pending(self):
            return [{"decision_id": "d" * 400, "decision_type": "t" * 400, "context_json": "{}"}] * pending

    body = build_daily_digest(decisions_store=Decisions(), workflow_orchestrator=None, workspace_root=str(tmp_path),
                              delivery=["Done: 1 in 24 h", "task_1 failed 6 times"]).markdown_body
    assert "• Done: 1 in 24 h" in body and "task\\_1 failed" in body and len(body) < 4096
