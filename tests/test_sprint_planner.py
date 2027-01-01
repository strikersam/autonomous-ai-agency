"""The agency plans, tracks and closes its own weekly sprint (agents/sprint_planner.py)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import agents.store as agent_store_module
import tasks.independent_verifier as verifier
from agents import agile_api, sprint_planner, sprint_store, sprint_team
from agents.agile_sprints import AgileManager, SprintStatus, StoryStatus
from agents.store import AgentDefinition, AgentStore
from tasks import company_repo
from tasks.models import Task, TaskPriority, TaskStatus
from tasks.store import TaskStore

NOW = datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc)


class _Collection:
    """The few calls sprint_store makes, on a dict that outlives a manager."""

    def __init__(self) -> None:
        self.docs: dict[str, dict] = {}
        self.broken = False

    def find(self, _query):
        if self.broken:
            raise RuntimeError("database down")
        return self

    def sort(self, key, direction):
        self.rows = sorted(self.docs.values(), key=lambda d: d[key], reverse=direction < 0)
        return self

    def limit(self, count):
        self.rows = self.rows[:count]
        return self

    async def to_list(self, length):
        return [dict(d) for d in self.rows[:length]]

    async def update_one(self, query, change, upsert):
        self.docs[query["key"]] = {**self.docs.get(query["key"], {}), **change["$set"]}


@pytest.fixture()
def world(monkeypatch):
    w = SimpleNamespace(mgr=AgileManager(), col=_Collection(), store=TaskStore(), agents=AgentStore(),
                        company=None, answer="[]", asked=[], autonomy=True)

    async def company():
        return w.company

    async def of_platform(owner):
        return owner == "system"

    async def ask(priorities, families, tasks):
        w.asked.append((priorities, families, [t.title for t in tasks]))
        if isinstance(w.answer, Exception):
            raise w.answer
        return w.answer

    monkeypatch.setattr(agile_api, "_get_mgr", lambda: w.mgr)
    monkeypatch.setattr(sprint_store, "_collection", lambda: w.col)
    monkeypatch.setattr(agent_store_module, "_store", w.agents)
    monkeypatch.setattr(sprint_team, "own_company", company)
    monkeypatch.setattr(company_repo, "_may_use_platform_token", of_platform)
    monkeypatch.setattr(sprint_team, "_ask", ask)
    monkeypatch.setattr(verifier, "full_autonomy", lambda: w.autonomy)
    return w


async def _add(w, title: str, **fields) -> Task:
    task = Task(owner_id=fields.pop("owner", "system"), title=title, pending_agent_run=fields.pop("pending", True), **fields)
    await w.store.create(task)
    return task


async def _finish(w, task: Task, status: TaskStatus = TaskStatus.DONE) -> None:
    stored = await w.store.get(task.task_id)
    stored.status, stored.pending_agent_run = status, False
    await w.store.update(stored)


async def _run(w, days: float = 0) -> None:
    await sprint_planner.run_cycle(w.store, now=NOW + timedelta(days=days))


async def test_a_week_starts_with_the_most_urgent_tasks_up_to_the_capacity(world):
    for n in range(12):
        await _add(world, f"Tidy module {n}")
    urgent = await _add(world, "Repair the login", priority=TaskPriority.HIGH)
    await _run(world)
    (sprint,) = world.mgr.active_sprints()
    assert (sprint.name, sprint.automatic, sprint.total_points) == ("Week of 31 December 2026", True, 30)
    assert sprint.stories[0].story_id == urgent.task_id
    assert (await world.store.get(urgent.task_id)).sprint_id == sprint.sprint_id
    assert sprint.end_date - sprint.start_date == timedelta(days=7)
    assert sum(1 for t in await world.store.list_all() if t.sprint_id) == 10


async def test_nothing_is_planned_without_tasks_or_with_autonomy_off(world):
    await _run(world)
    assert not world.mgr._sprints
    world.autonomy = False
    await _add(world, "Tidy module")
    await _run(world)
    assert not world.mgr._sprints


async def test_a_sprint_a_person_started_is_left_alone(world):
    mine = world.mgr.create_sprint("Mine")
    mine.start()
    await _add(world, "Tidy module")
    await _run(world)
    await _run(world, days=30)
    assert world.mgr.active_sprints() == [mine]


async def test_tasks_waiting_for_a_person_are_not_planned(world):
    await _add(world, "Buy a domain", requires_approval=True)
    await _run(world)
    assert not world.mgr._sprints


async def test_progress_follows_the_tasks(world):
    done, dropped, open_ = [await _add(world, f"Tidy module {n}") for n in range(3)]
    await _run(world)
    await _finish(world, done)
    await _finish(world, dropped, TaskStatus.WONT_DO)
    await _run(world, days=1)
    (sprint,) = world.mgr.active_sprints()
    assert {s.story_id: s.status for s in sprint.stories} == {
        done.task_id: StoryStatus.DONE, open_.task_id: StoryStatus.TODO}
    assert sprint.standup[0] == "1 of 2 tasks finished or closed, 0 running"


async def test_a_finished_week_is_reviewed_and_its_open_tasks_move_on(world):
    done, failed, open_ = [await _add(world, f"Tidy module {n}") for n in range(3)]
    await _run(world)
    await _finish(world, done)
    await _finish(world, failed, TaskStatus.FAILED)
    await _run(world, days=7)
    old, new = world.mgr._sprints.values()
    assert old.status is SprintStatus.COMPLETED and new.status is SprintStatus.ACTIVE
    review = sprint_planner.summary(old)
    assert review["went_well"] == ["1 of 3 tasks finished (3 of 9 points)"]
    assert review["went_poorly"] == ["Failed: Tidy module 1"]
    assert review["action_items"] == ["1 unfinished task moves to the next sprint"]
    assert (await world.store.get(open_.task_id)).sprint_id == new.sprint_id
    assert [s.story_id for s in new.stories] == [open_.task_id]


async def test_a_running_task_is_not_touched_and_joins_later(world):
    task = await _add(world, "Tidy module")
    await _run(world)
    old = (await world.store.get(task.task_id)).sprint_id
    running = await world.store.get(task.task_id)
    running.status, running.pending_agent_run = TaskStatus.IN_PROGRESS, False
    await world.store.update(running)
    await _add(world, "Another")
    await _run(world, days=7)
    assert (await world.store.get(task.task_id)).sprint_id == old
    paused = await world.store.get(task.task_id)
    paused.pending_agent_run = True
    await world.store.update(paused)
    await _run(world, days=7.1)
    (new,) = world.mgr.active_sprints()
    assert (await world.store.get(task.task_id)).sprint_id == new.sprint_id != old


async def test_an_empty_sprint_is_filled_again_early_in_the_week(world):
    first = await _add(world, "First")
    await _run(world)
    await _finish(world, first)
    second = await _add(world, "Second")
    await _run(world, days=1)
    (sprint,) = world.mgr.active_sprints()
    assert sprint.get_story(second.task_id) and sprint.scope_added == 3


async def test_sprints_survive_a_restart_and_a_broken_database_starts_none(world):
    await _add(world, "Tidy module")
    await _run(world)
    before = sprint_store.to_doc(world.mgr.active_sprints()[0])
    world.mgr = AgileManager()
    world.col.broken = True
    await _run(world, days=1)
    assert not world.mgr._sprints
    world.col.broken = False
    assert await sprint_store.refresh(world.mgr)
    after = sprint_store.to_doc(world.mgr.active_sprints()[0])
    assert {**after, "saved_at": 0} == {**before, "saved_at": 0}


async def test_the_pace_of_earlier_weeks_sets_the_capacity(world):
    assert sprint_planner._capacity(world.mgr) == 30
    for n, points in enumerate((40, 60, 50)):
        sprint = world.mgr.create_sprint(f"w{n}")
        sprint.automatic, sprint.status, sprint._historical_velocity = True, SprintStatus.COMPLETED, [points]
        sprint.end_date = NOW + timedelta(days=7 * n)
    assert sprint_planner._capacity(world.mgr) == 60
    oldest = world.mgr.create_sprint("old")
    oldest.automatic, oldest.status, oldest._historical_velocity = True, SprintStatus.COMPLETED, [1]
    oldest.end_date = NOW - timedelta(days=7)
    assert sprint_planner._capacity(world.mgr) == 60  # whatever order the database returns them in


async def test_company_priorities_and_specialists_shape_the_plan(world):
    world.company = SimpleNamespace(id="c1", priorities=["Grow search traffic", "Fewer errors"])
    await world.agents.create(AgentDefinition(agent_id="specialist:s1", owner_id="c1", name="SEO", role="seo",
                                              tags=["company:c1"], is_public=True))
    tidy, errors, seo = [await _add(world, t) for t in ("Tidy module", "Catch the timeout", "Write page titles")]
    urgent = await _add(world, "Repair the login", priority=TaskPriority.HIGH)
    # The queue offers the urgent task first, then the others by age.
    world.answer = ('Here: [{"task": 1, "priority": 0}, {"task": 2, "priority": 0, "specialist": "ceo"}, '
                    '{"task": 3, "priority": 2}, {"task": 4, "priority": 1, "specialist": "SEO"}, '
                    '{"task": 99, "priority": 1}, "junk"]')
    await _run(world)
    (sprint,) = world.mgr.active_sprints()
    assert [s.story_id for s in sprint.stories] == [
        t.task_id for t in (urgent, seo, errors, tidy)]
    assert world.asked == [(["Grow search traffic", "Fewer errors"], ["seo"],
                            ["Repair the login", "Tidy module", "Catch the timeout", "Write page titles"])]
    assert (await world.store.get(seo.task_id)).agent_id == "specialist:s1"
    assert (await world.store.get(tidy.task_id)).agent_id is None


async def test_work_of_other_owners_and_companies_is_never_planned_or_shown_to_the_model(world):
    world.company = SimpleNamespace(id="c1", priorities=["Grow"])
    mine = await _add(world, "Ours", tags=["company:c1"])
    await _add(world, "Secret of a tenant", owner="tenant")
    await _add(world, "Tenant using our tag", owner="tenant", tags=["company:c1"])
    await _add(world, "Another company by id", company_id="other")
    await _add(world, "Another company by tag", tags=["company:other"])
    await _add(world, "Put into our sprint by a tenant", owner="tenant", sprint_id="week-20261231")
    await _run(world)
    await _run(world, days=1)
    (sprint,) = world.mgr.active_sprints()
    assert [s.story_id for s in sprint.stories] == [mine.task_id]
    assert [titles for _, _, titles in world.asked] == [["Ours"]]


async def test_a_task_that_changed_meanwhile_or_runs_is_not_written(world, monkeypatch):
    sprint = world.mgr.create_sprint("s")
    task = await _add(world, "Tidy module")
    read = world.store.get_with_version

    async def finished_right_after_reading(task_id):
        answer = await read(task_id)
        await _finish(world, answer[0].model_copy(deep=True))
        return answer

    monkeypatch.setattr(world.store, "get_with_version", finished_right_after_reading)
    assert not await sprint_planner._assign(world.store, task, sprint)
    monkeypatch.undo()
    assert (await world.store.get(task.task_id)).status is TaskStatus.DONE
    running = await _add(world, "Running", status=TaskStatus.IN_PROGRESS, pending=False)
    assert not await sprint_planner._assign(world.store, running, sprint)
    assert (await world.store.get(running.task_id)).sprint_id is None and not sprint.story_count


async def test_a_task_larger_than_the_capacity_is_planned_alone(world):
    big = await _add(world, "Rewrite everything", story_points=100)
    await _add(world, "Small")
    await _run(world)
    assert [s.story_id for s in world.mgr.active_sprints()[0].stories] == [big.task_id]


async def test_a_large_task_joins_a_finished_sprint_instead_of_asking_the_model_forever(world):
    world.company = SimpleNamespace(id="c1", priorities=["Grow"])
    small = await _add(world, "Small")
    await _run(world)
    await _finish(world, small)
    big = await _add(world, "Rewrite everything", story_points=100)
    for days in (1, 1.1, 1.2):
        await _run(world, days=days)
    assert world.mgr.active_sprints()[0].get_story(big.task_id) and len(world.asked) == 2


@pytest.mark.parametrize("meanwhile", ["closed", "switched off"])
async def test_what_a_person_does_while_the_model_thinks_stands(world, monkeypatch, meanwhile):
    world.company = SimpleNamespace(id="c1", priorities=["Grow"])

    async def ask(*_args):
        if meanwhile == "closed":
            sprint = sprint_planner._new_sprint(NOW)
            sprint.start()
            sprint.complete()
            world.mgr._sprints[sprint.sprint_id] = sprint
        else:
            world.autonomy = False
        return "[]"

    monkeypatch.setattr(sprint_team, "_ask", ask)
    task = await _add(world, "Tidy module")
    await _run(world)
    assert not world.mgr.active_sprints() and (await world.store.get(task.task_id)).sprint_id is None


@pytest.mark.parametrize("fields, running", [
    ({}, True), ({"pending_agent_run": True}, False),
    ({"pending_agent_run": True, "rerun_requested": True}, True),
    ({"requires_approval": True}, False), ({"requires_approval": True, "execution_approved": True}, True),
])
async def test_only_work_an_agent_has_counts_as_running(world, fields, running):
    fields = {"pending_agent_run": False, **fields}
    task = Task(owner_id="system", title="T", status=TaskStatus.IN_PROGRESS, **fields)
    await world.store.create(task)
    sprint = sprint_planner._new_sprint(NOW)
    assert await sprint_planner._assign(world.store, task, sprint) is not running
    assert sprint_team.standup(sprint, [task], NOW)[0].endswith("1 running" if running else "0 running, 1 waiting")


async def test_left_over_work_keeps_to_the_capacity_in_later_cycles(world):
    for n in range(10):
        await _add(world, f"Tidy module {n}")
    await _run(world)
    for days in (7, 7.1, 7.2):  # nothing was finished: the capacity is now the minimum, 15 points
        await _run(world, days=days)
    (new,) = world.mgr.active_sprints()
    assert new.total_points == 15


async def test_the_lock_is_free_while_the_model_thinks(world, monkeypatch):
    world.company, locked = SimpleNamespace(id="c1", priorities=["Grow"]), []

    async def ask(*_args):
        locked.append(sprint_store.lock.locked())
        world.mgr.create_sprint("Mine").start()  # a person is faster
        return "[]"

    monkeypatch.setattr(sprint_team, "_ask", ask)
    await _add(world, "Tidy module")
    await _run(world)
    assert locked == [False]
    assert [s.name for s in world.mgr.active_sprints()] == ["Mine"]


async def test_a_change_made_in_memory_is_stored_not_overwritten(world):
    sprint = world.mgr.create_sprint("By the skill")
    await sprint_store.refresh(world.mgr)
    sprint.start()
    await sprint_store.refresh(world.mgr)
    assert world.mgr.get_sprint(sprint.sprint_id).status is SprintStatus.ACTIVE
    world.mgr = AgileManager()
    await sprint_store.refresh(world.mgr)
    assert world.mgr.get_sprint(sprint.sprint_id).status is SprintStatus.ACTIVE


async def test_sprints_are_kept_in_a_real_sqlite_file(world, monkeypatch, tmp_path):
    from packages.storage.sqlite import SQLiteStore

    database = SQLiteStore(str(tmp_path / "t.db"))
    monkeypatch.setattr(sprint_store, "_collection", lambda: getattr(database, sprint_store.COLLECTION))
    await _add(world, "Tidy module")
    await _run(world)
    world.mgr = AgileManager()
    assert await sprint_store.refresh(world.mgr)
    assert world.mgr.active_sprints()[0].story_count == 1
    await database.close()


def test_task_titles_in_sprints_are_for_admins(world):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    sprint = world.mgr.create_sprint("Week", goal="Finish 1 tasks, first: Secret work")
    sprint.automatic, sprint.standup = True, ["0 of 1 tasks finished", "Stuck: Secret work"]
    sprint_planner._put(sprint, Task(owner_id="system", title="Secret work"))
    sprint.start()
    sprint.add_retro_note(went_poorly="Failed: Secret work")
    seen = {}
    for role in ("admin", "user"):
        app = FastAPI()

        @app.middleware("http")
        async def sign_in(request, call_next, role=role):
            request.state.user = {"email": "x@example.com", "role": role}
            return await call_next(request)

        app.include_router(agile_api.agile_router)
        seen[role] = TestClient(app).get("/api/agile/sprints").text
    assert seen["admin"].count("Secret work") == 3
    assert "Secret work" not in seen["user"] and '"story_count":1' in seen["user"]


@pytest.mark.parametrize("answer", [RuntimeError("no provider"), "no json", "[broken]", "{}"])
async def test_without_a_usable_answer_the_queue_order_stands(world, answer):
    world.company, world.answer = SimpleNamespace(id="c1", priorities=["Grow"]), answer
    first, second = await _add(world, "First"), await _add(world, "Second")
    await _run(world)
    assert [s.story_id for s in world.mgr.active_sprints()[0].stories] == [first.task_id, second.task_id]


def test_a_person_s_choice_of_agent_and_started_work_are_kept():
    def task(**fields):
        return Task(owner_id="u", title="t", **fields)

    auto = task(agent_id="agent_x")
    auto.add_log("Auto-assigned", event_type="agent_auto_assigned", actor="system", task_status=auto.status,
                 metadata={"agent_id": "agent_x"})
    assert sprint_team.may_reassign(task()) and sprint_team.may_reassign(auto)
    assert not sprint_team.may_reassign(task(agent_id="agent_x"))
    assert not sprint_team.may_reassign(task(started_at=1.0))
    assert not sprint_team.may_reassign(task(agent_id="specialist:s1"))


async def test_the_two_agents_are_listed_and_never_picked_for_coding(world):
    await _add(world, "Tidy module")
    await _run(world)
    await _run(world, days=1)
    team = {a.agent_id: a for a in await world.agents.list_all()}
    assert set(team) == {sprint_team.DELIVERY_MANAGER, sprint_team.SCRUM_MASTER}
    assert all(a.last_used_at for a in team.values())
    assert await world.agents.list_for_user("system", include_public=True) == []


def test_the_standup_names_what_is_stuck():
    sprint = AgileManager().create_sprint("s")
    stuck = Task(owner_id="u", title="Deploy", status=TaskStatus.BLOCKED)
    late = Task(owner_id="u", title="Old one")
    late.updated_at = (NOW - timedelta(days=3)).timestamp()
    fresh = Task(owner_id="u", title="New one")
    fresh.updated_at = NOW.timestamp()
    for task in (stuck, late, fresh):
        sprint_planner._put(sprint, task)
    assert sprint_team.standup(sprint, [stuck, late, fresh], NOW) == [
        "0 of 3 tasks finished or closed, 0 running", "Stuck: Deploy", "No progress for two days: Old one"]


async def test_planned_tasks_run_before_others_of_the_same_priority(world):
    await _add(world, "Older, not planned")
    planned = await _add(world, "Planned", sprint_id="week-1")
    urgent = await _add(world, "Urgent", priority=TaskPriority.HIGH)
    assert [t.task_id for t in await world.store.list_pending(limit=2)] == [urgent.task_id, planned.task_id]


@pytest.mark.parametrize("day, done, health", [
    (0, 0, "on_track"), (2, 0, "at_risk"), (4, 0, "off_track"), (4, 5, "on_track"), (6, 10, "complete")])
def test_health_compares_the_time_used_with_the_work_done(day, done, health):
    sprint = AgileManager().create_sprint("s")
    for n in range(10):
        sprint_planner._put(sprint, Task(owner_id="u", title=str(n), story_points=1,
                                         status=TaskStatus.DONE if n < done else TaskStatus.TODO))
    sprint.start(7)
    sprint.start_date, sprint.end_date = NOW, NOW + timedelta(days=7)
    assert sprint_planner.pace(sprint, NOW + timedelta(days=day)) == health


async def test_the_dispatcher_runs_it_every_ten_minutes_and_survives_an_error(world, monkeypatch):
    clock, runs = [1000.0], []

    async def cycle(_store):
        runs.append(clock[0])
        raise RuntimeError("boom")

    monkeypatch.setattr(sprint_planner, "_last_run", None)
    monkeypatch.setattr(sprint_planner.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(sprint_planner, "run_cycle", cycle)
    for step in (0, 500, 100, 599, 1):
        clock[0] += step
        await sprint_planner.tick(world.store)
    assert runs == [1600.0, 2200.0]
