"""Home's numbers come from stored tasks (services/home_summary.py, backend/home_api.py)."""
from __future__ import annotations

import time

import pytest

from backend import home_api
from packages.storage.sqlite import SQLiteStore
from services import home_summary
from tasks.models import Task, TaskStatus, TaskVerification
from tasks.store import TaskStore

NOW = 1_798_770_000.0  # 2027-01-01
DAY = 86400.0
PR = "https://github.com/acme/site/pull/12"


@pytest.fixture(params=["memory", "database"])
async def store(request, tmp_path):
    if request.param == "memory":
        yield TaskStore()
        return
    database = SQLiteStore(str(tmp_path / "t.db"))
    yield TaskStore(db=database)
    await database.close()


async def _add(store, title, status=TaskStatus.DONE, days_ago=0.0, **fields):
    at = NOW - days_ago * DAY
    task = Task(owner_id=fields.pop("owner", "system"), title=title, status=status, created_at=at, updated_at=at,
                completed_at=at if status is TaskStatus.DONE else None, **fields)
    await store.create(task)
    return task


async def test_finished_work_per_week_and_its_results(store):
    await _add(store, "Repair login", days_ago=1, result="## Done\n\n**The login works again** on phones.\nMore",
               verification=TaskVerification(verdict="PASS", verifier="v", evidence=[f"Pull request {PR}"]))
    await _add(store, "Write titles", days_ago=2)
    await _add(store, "Older", days_ago=9)
    await _add(store, "Too old", days_ago=20)
    await _add(store, "Open", TaskStatus.TODO)
    found = await home_summary.summary(store, None, now=NOW)
    assert (found["finished_this_week"], found["finished_week_before"]) == (2, 1)
    assert len(found["days"]) == 14 and found["days"][-1]["date"] == "2027-01-01"
    assert [r["title"] for r in found["results"]] == ["Repair login", "Write titles", "Older"]
    assert found["results"][0]["pr_url"] == PR
    assert found["results"][0]["outcome"] == "The login works again on phones."
    assert found["results"][1]["pr_url"] is None


async def test_problems_the_agency_found_itself_outlive_a_restart(store):
    tag = ["auto-improvement", "bug"]
    await _add(store, "Fixed one", days_ago=3, tags=tag)
    await _add(store, "Being fixed", TaskStatus.IN_PROGRESS, tags=tag)
    await _add(store, "Given up", TaskStatus.FAILED, days_ago=1, tags=tag)
    await _add(store, "Dropped", TaskStatus.WONT_DO, tags=tag)
    await _add(store, "Asked by a person", TaskStatus.FAILED)
    repair = (await home_summary.summary(store, None, now=NOW))["self_repair"]
    assert (repair["fixed"], repair["fixing"], repair["stuck"]) == (1, 1, 1)
    assert [(r["title"], r["state"]) for r in repair["recent"]] == [
        ("Being fixed", "fixing"), ("Given up", "stuck"), ("Fixed one", "fixed")]


async def test_a_user_sees_own_and_agency_work_only(store):
    await _add(store, "Mine", owner="u1")
    await _add(store, "Agency")
    await _add(store, "Somebody else's", owner="u2", tags=["auto-improvement"])
    mine = await home_summary.summary(store, "u1", now=NOW)
    assert {r["title"] for r in mine["results"]} == {"Mine", "Agency"}
    assert mine["self_repair"]["fixed"] == 0
    assert (await home_summary.summary(store, None, now=NOW))["finished_this_week"] == 3


async def test_dates_stored_as_text_count_and_an_unknown_date_does_not(store):
    texts = await _add(store, "Old format", tags=["auto-improvement"])
    undated = await _add(store, "Undated")
    for task, change in ((texts, {"updated_at": "2026-12-31T10:00:00+00:00", "completed_at": "2026-12-31T10:00:00+00:00"}),
                         (undated, {"completed_at": None})):
        if store._mode == "mongo":
            await store._collection.update_one({"task_id": task.task_id}, {"$set": change})
        else:
            store._mem[task.task_id].update(change)
    found = await home_summary.summary(store, None, now=NOW)
    assert [r["title"] for r in found["results"]] == ["Old format"]
    assert found["finished_this_week"] == 1 and found["self_repair"]["fixed"] == 1


async def test_a_number_that_is_too_low_says_so(store, monkeypatch):
    monkeypatch.setattr(home_summary, "_MAX_ROWS", 2)
    for n in range(3):
        await _add(store, f"T{n}", days_ago=n)
    assert (await home_summary.summary(store, None, now=NOW))["capped"] is True
    monkeypatch.setattr(home_summary, "_MAX_ROWS", 9)
    assert (await home_summary.summary(store, None, now=NOW))["capped"] is False


def test_a_very_long_line_does_not_block_the_server():
    started = time.perf_counter()
    home_summary._headline("[" * 200_000 + "\n" + "x" * 30)
    assert time.perf_counter() - started < 1


async def test_without_tasks_everything_is_zero(store):
    found = await home_summary.summary(store, None, now=NOW)
    assert found["results"] == [] and found["finished_this_week"] == 0 and len(found["days"]) == 14


async def test_one_read_serves_several_tabs_but_not_another_user(monkeypatch):
    asked = []

    async def summary(_store, owner):
        asked.append(owner)
        return {"owner": owner}

    monkeypatch.setattr(home_api, "_kept", {})
    monkeypatch.setattr(home_summary, "summary", summary)
    admin, user = {"email": "a@example.com", "role": "admin"}, {"email": "u@example.com", "role": "user"}
    for who in (admin, admin, user, user):
        await home_api.get_home_summary(who)
    assert asked[0] is None and len(asked) == 2 and asked[1]
    home_api._kept["admin"] = (time.monotonic() - 60, {})
    await home_api.get_home_summary(admin)
    assert len(asked) == 3


def test_it_needs_a_sign_in(client):
    assert client.get("/api/home/summary").status_code == 401
