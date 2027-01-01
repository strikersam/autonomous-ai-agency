"""tasks/review_autopilot.py: unproven work goes back to the agent, and who decides about finished work."""
from __future__ import annotations

from packages.config import control_overrides
from tasks import review_autopilot as ra
from tasks.models import TaskStatus
from tests.test_review_autopilot import (  # noqa: F401 - _controls, autonomy and store are fixtures
    _controls, _in_review, _judge, _parked, autonomy, store,
)

async def test_unproven_work_goes_back_with_the_reason(store):
    """2026-12-31: a release task whose tests never ran was put in front of the operator to approve."""
    task = _in_review()
    task.add_log("The reviewing agent approved the change, but no tests or checks were run against it, so it is not "
                 "verified yet (rule 49). Check the result yourself.", event_type="verification_unbacked")
    await store.create(task)
    await ra.run_review_autopilot(store)
    saved = await store.get(task.task_id)
    assert saved.status is TaskStatus.IN_PROGRESS and saved.pending_agent_run
    said = saved.comments[-1].body
    assert "no tests or checks were run against it" in said and "yourself" not in said


async def test_the_reason_of_an_older_run_is_not_repeated(store):
    task = _in_review()
    task.add_log("old reason", event_type="verification_unbacked")
    task.add_log("started again", event_type="execution_context")
    await store.create(task)
    await ra.run_review_autopilot(store)
    assert (await store.get(task.task_id)).comments == []


async def test_finished_work_does_not_wait_for_the_judging_of_new_ideas(store, monkeypatch):
    done = await store.create(_in_review(result="I fixed it."))
    await store.create(_parked())
    seen: list = []

    async def judge(task):
        seen.append((await store.get(done.task_id)).status)
        return None

    monkeypatch.setattr(ra, "_judge_plan", judge)
    await ra.run_review_autopilot(store)
    assert seen == [TaskStatus.IN_PROGRESS]


async def test_judging_new_ideas_stops_after_a_while(store, monkeypatch):
    calls: list = []
    _judge(monkeypatch, None, calls)
    for _ in range(3):
        await store.create(_parked())
    monkeypatch.setattr(ra, "_GATE_SECONDS", -1)
    await ra.run_review_autopilot(store)
    assert calls == []


async def test_who_decides_about_finished_work(autonomy):
    risky = _in_review(tags=["risk:high-change"])
    autonomy(True)
    assert ra.agency_reviews(_in_review()) and ra.agency_reviews(risky)
    autonomy(False)
    assert ra.agency_reviews(_in_review()) and not ra.agency_reviews(risky)
    control_overrides.apply_overrides({"AGENCY_REVIEW_AUTOPILOT": "false"})
    assert not ra.agency_reviews(_in_review())


async def test_an_unproven_purchase_waits_for_a_person(store, autonomy):
    """Another run could pay a second time."""
    autonomy(True)
    task = _in_review(tags=["risk:spend"])
    await store.create(task)
    await ra.run_review_autopilot(store)
    assert (await store.get(task.task_id)).status is TaskStatus.IN_REVIEW
    assert not ra.agency_reviews(task)
    with_pr = _in_review(description="Customers can pay again", result="Opened https://github.com/o/r/pull/7")
    assert ra.agency_reviews(with_pr)


async def test_the_kill_switch_leaves_finished_work_to_a_person(monkeypatch):
    monkeypatch.setenv("AGENCY_KILL_SWITCH", "true")
    assert not ra.agency_reviews(_in_review())


async def test_a_slow_reviewer_reaches_every_idea(store, monkeypatch):
    calls: list = []
    monkeypatch.setattr(ra, "_asked_at", {})
    _judge(monkeypatch, None, calls)
    ideas = {(await store.create(_parked(title=f"Idea {i}"))).task_id for i in range(4)}
    monkeypatch.setattr(ra, "_PLAN_CHECKS_PER_PASS", 2)
    await ra.run_review_autopilot(store)
    await ra.run_review_autopilot(store)
    assert len(calls) == 4 and set(calls) == ideas


async def test_purchases_that_wait_for_a_person_do_not_hide_older_work(store, autonomy, monkeypatch):
    autonomy(True)
    monkeypatch.setattr(ra, "_SCAN", 3)
    older = await store.create(_in_review(result="I fixed it.", created_at=1.0))
    for _ in range(7):
        await store.create(_in_review(tags=["risk:spend"]))
    await ra.run_review_autopilot(store)
    assert (await store.get(older.task_id)).status is TaskStatus.IN_PROGRESS
