"""With a separate worker the web process starts no agency work (2027-01-01).

Each deploy of the web process cut off the tasks running in it. ``RUN_BACKGROUND_IN_WEB=false``
already moved the dispatcher away, but the heartbeats, the board's buttons and the web
process's own scheduler still started work there.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from agent.schedule_store import ScheduleStore
from packages.scheduler.scheduler import AgentScheduler
from packages.scheduler.sync import ScheduleSync
from services import process_role, web_companion, worker_duties, worker_status
from tasks import deploy_hold


@pytest.fixture(autouse=True)
def _clean():
    yield
    process_role.leave_work_to_worker(False)
    deploy_hold.release()


@pytest.fixture
def web_only():
    process_role.leave_work_to_worker(True)


class _Rows:
    """A schedule store shared by two schedulers, like the database."""

    def __init__(self):
        self.rows, self.down = {}, False

    def load_all(self):
        return [] if self.down else [dict(r) for r in self.rows.values()]

    def read_all(self):
        return None if self.down else self.load_all()

    def upsert(self, doc):
        self.rows[doc["job_id"]] = dict(doc)

    def record_run(self, job_id, last_run, run_count, fail_count):
        if job_id in self.rows:
            self.rows[job_id].update(last_run=last_run, run_count=run_count, fail_count=fail_count)

    def remove(self, job_id):
        self.rows.pop(job_id, None)
        return True


@pytest.fixture
def pair():
    rows = _Rows()
    web, worker = AgentScheduler(persistence=rows), AgentScheduler(persistence=rows)
    yield rows, web, worker
    web.shutdown()
    worker.shutdown()


async def _settle():
    await asyncio.sleep(0.05)


# ── Nothing starts in the web process ─────────────────────────────────────────


@pytest.mark.anyio
async def test_the_heartbeat_leaves_waiting_tasks_to_the_worker(web_only):
    from tasks.heartbeat import run_next_task

    answer = await run_next_task(object(), workspace_root=".", wait_s=1, intake_timeout_s=1)
    assert answer == {"ran": False, "skipped": "the worker runs the tasks"}


def test_a_board_button_only_queues(web_only):
    from starlette.background import BackgroundTasks

    from tasks.api import _queue_task_execution

    background = BackgroundTasks()
    _queue_task_execution(background, None, "t1")
    assert background.tasks == []


@pytest.mark.anyio
async def test_the_public_tick_starts_no_ceo_cycle(web_only, monkeypatch):
    import backend.server as server

    monkeypatch.setattr(server, "_cron_secret_ok", lambda request: True)
    monkeypatch.setattr("agent.agency.get_agency", lambda: pytest.fail("a CEO cycle in the web process"))
    body = await server.autonomy_tick(None)
    assert body["ceo"]["triggered"] is False and "worker" in body["dispatch"]["skipped"]


@pytest.mark.anyio
async def test_the_web_scheduler_fires_by_hand_only(pair):
    _, web, _ = pair
    fired = []
    web.set_on_fire(lambda job: fired.append(job.job_id))
    web.fires_on_cron = False
    job = web.create(name="daily", cron="0 9 * * *", instruction="x")
    web._fire_on_cron(job.job_id)
    assert fired == []
    web.trigger(job.job_id)
    assert fired == [job.job_id]


@pytest.mark.anyio
async def test_start_and_stop_switch_the_role(monkeypatch):
    async def no_rows(scheduler):
        return None

    monkeypatch.setattr("services.background._hydrate_scheduler_bounded", no_rows)
    scheduler = AgentScheduler(persistence=_Rows())
    loops = await web_companion.start(scheduler, object())
    assert process_role.worker_does_the_work() and not scheduler.fires_on_cron
    for loop in loops:
        loop.cancel()
    web_companion.stop(scheduler)
    assert not process_role.worker_does_the_work() and scheduler.fires_on_cron
    scheduler.shutdown()


# ── Schedules reach the other process ─────────────────────────────────────────


@pytest.mark.anyio
async def test_a_schedule_from_the_dashboard_reaches_the_worker_with_every_change(pair):
    _, web, worker = pair
    sync = ScheduleSync(worker)
    job = web.create(name="daily", cron="0 9 * * *", instruction="x")
    await _settle()
    await sync.once()
    assert worker.get(job.job_id).cron == "0 9 * * *"

    web.toggle(job.job_id, enabled=False)
    web.get(job.job_id).cron = "0 10 * * *"
    web.rename(job.job_id, name="later")
    await _settle()
    await sync.once()
    there = worker.get(job.job_id)
    assert (there.enabled, there.cron, there.name) == (False, "0 10 * * *", "later")

    other = web.create(name="other", cron="0 9 * * *", instruction="y")
    web.delete(job.job_id)
    await _settle()
    await sync.once()
    assert [j.job_id for j in worker.list()] == [other.job_id]


@pytest.mark.anyio
async def test_a_job_switched_on_again_fires_again(pair):
    _, web, worker = pair
    fired = []
    worker.set_on_fire(lambda job: fired.append(job.job_id))
    sync = ScheduleSync(worker)
    job = web.create(name="daily", cron="0 9 * * *", instruction="x")
    for enabled in (False, True):
        web.toggle(job.job_id, enabled=enabled)
        await _settle()
        await sync.once()
        worker._fire_on_cron(job.job_id)
    assert fired == [job.job_id]


@pytest.mark.anyio
async def test_a_pause_made_by_the_worker_ends_from_the_dashboard(pair):
    pytest.importorskip("apscheduler")
    _, web, worker = pair
    here, there = ScheduleSync(web), ScheduleSync(worker)
    job = worker.create(name="daily", cron="0 9 * * *", instruction="x")
    worker.toggle(job.job_id, enabled=False)
    await _settle()
    assert worker._aps.get_job(job.job_id).next_run_time is None
    await here.once()
    web.toggle(job.job_id, enabled=True)
    await _settle()
    await there.once()
    assert worker._aps.get_job(job.job_id).next_run_time is not None


async def _in_both(pair, count=1):
    _, web, worker = pair
    jobs = [web.create(name=f"j{i}", cron="0 9 * * *", instruction="x") for i in range(count)]
    await _settle()
    sync = ScheduleSync(worker)
    await sync.once()
    assert len(worker.list()) == count
    return sync, jobs


async def _fail(_job):
    raise RuntimeError("no database")


@pytest.mark.anyio
@pytest.mark.parametrize("purge", [False, True])
async def test_deleting_every_schedule_reaches_the_worker(pair, purge):
    _, web, worker = pair
    sync, jobs = await _in_both(pair, 2)
    if purge:
        await web.purge_all()
    else:
        for job in jobs:
            web.delete(job.job_id)
    await _settle()
    await sync.once()
    assert worker.list() == []


@pytest.mark.anyio
async def test_a_schedule_deleted_right_after_the_start_is_dropped(pair):
    _, web, worker = pair
    job = web.create(name="daily", cron="0 9 * * *", instruction="x")
    await _settle()
    await worker.hydrate()
    web.delete(job.job_id)
    await _settle()
    await ScheduleSync(worker).once()
    assert worker.list() == []


@pytest.mark.anyio
async def test_a_schedule_that_could_not_be_stored_is_stored_later(pair):
    rows, web, _ = pair
    stored, rows.upsert = rows.upsert, lambda doc: False
    job = web.create(name="daily", cron="0 9 * * *", instruction="x")
    await _settle()
    sync = ScheduleSync(web)
    await sync.once()
    assert web.list() == [job]
    rows.upsert = stored
    await sync.once()
    assert job.job_id in rows.rows and web.list() == [job] and not web._unsaved


@pytest.mark.anyio
@pytest.mark.parametrize("taken_over", [False, True])
async def test_a_late_save_brings_back_no_deleted_schedule(pair, taken_over):
    rows, web, worker = pair
    job = (worker if taken_over else web).create(name="daily", cron="0 9 * * *", instruction="x")
    await _settle()
    sync = ScheduleSync(web)
    await sync.once()
    stored, rows.upsert = rows.upsert, lambda doc: False
    web.toggle(job.job_id, enabled=False)
    await _settle()
    rows.upsert = stored
    rows.remove(job.job_id)  # the worker deleted it
    await sync.once()
    assert rows.rows == {} and web.list() == [] and not web._unsaved


@pytest.mark.anyio
async def test_a_failed_run_undoes_no_pause_and_no_delete(pair):
    rows, web, worker = pair
    _, (paused, deleted) = await _in_both(pair, 2)
    worker.set_on_fire(_fail)
    web.toggle(paused.job_id, enabled=False)
    web.delete(deleted.job_id)
    await _settle()
    worker._fire(paused.job_id)
    worker._fire(deleted.job_id)
    await _settle()
    assert rows.rows[paused.job_id]["enabled"] is False
    assert deleted.job_id not in rows.rows


@pytest.mark.anyio
async def test_the_workers_failures_show_in_the_dashboard(pair):
    _, web, worker = pair
    web.fires_on_cron = False
    _, (job,) = await _in_both(pair)
    worker.set_on_fire(_fail)
    worker._fire(job.job_id)
    await _settle()
    await ScheduleSync(web).once()
    assert web.get(job.job_id).fail_count == 1


@pytest.mark.anyio
async def test_a_change_during_the_read_is_kept(pair, monkeypatch):
    from packages.scheduler import sync as sync_module

    rows, web, _ = pair
    _, (job,) = await _in_both(pair)
    real = sync_module._store_call

    async def _paused_meanwhile(fn, *args):
        docs = await real(fn, *args)
        web.toggle(job.job_id, enabled=False)
        return docs

    monkeypatch.setattr(sync_module, "_store_call", _paused_meanwhile)
    await ScheduleSync(web).once()
    assert web.get(job.job_id).enabled is False
    await _settle()
    assert rows.rows[job.job_id]["enabled"] is False


@pytest.mark.anyio
async def test_a_one_time_job_is_made_again_after_the_worker_ran_the_last_one(pair):
    _, web, worker = pair
    web.fires_on_cron = False
    there = ScheduleSync(worker)
    ask = dict(name="agency: x", cron="* * * * *", run_once=True)
    first = web.create(instruction="1", **ask)
    await _settle()
    assert web.create(instruction="again", **ask) is first  # still waiting: no second one
    await _settle()
    await there.once()
    assert [job.instruction for job in worker.list()] == ["1"]
    worker._fire(first.job_id)
    await _settle()
    web.create(instruction="2", **ask)
    await _settle()
    await there.once()
    assert [job.instruction for job in worker.list()] == ["2"]


def test_a_schedule_store_tells_empty_from_unreachable(monkeypatch):
    monkeypatch.setenv("STORAGE_BACKEND", "mongo")
    from agent import schedule_store

    class _Collection:
        def find(self, *_):
            raise OSError("unreachable")

    tries = []
    monkeypatch.setattr(ScheduleStore, "_init_mongo", lambda self, **_: tries.append(1))
    store = ScheduleStore()
    store._mode, store._collection = "mongo", _Collection()
    assert store.load_all() == [] and store.read_all() is None
    store._mode = "memory"  # the first connection failed: try it again
    assert store.read_all() is None and len(tries) == 2
    assert schedule_store._backend() == "mongo"
    store.upsert({"job_id": "made-offline"})
    assert [r["job_id"] for r in store.load_all()] == ["made-offline"]  # as before


class _Collection:
    """What ScheduleStore uses of a MongoDB collection."""

    def __init__(self, *docs):
        self.docs, self.refuse = {d["job_id"]: d for d in docs}, False

    def find(self, *_):
        return list(self.docs.values())

    def replace_one(self, key, doc, upsert):
        if self.refuse:
            raise OSError("unreachable")
        self.docs[key["job_id"]] = doc


@pytest.mark.anyio
async def test_schedules_made_during_an_outage_are_stored_once(monkeypatch):
    monkeypatch.setenv("STORAGE_BACKEND", "mongo")
    database = _Collection({"job_id": "old", "name": "daily", "cron": "0 9 * * *", "enabled": False})
    monkeypatch.setattr(ScheduleStore, "_init_mongo", lambda self, **_: None)
    store = ScheduleStore()
    scheduler = AgentScheduler(persistence=store)
    sync = ScheduleSync(scheduler)
    try:
        scheduler.create(name="daily", cron="0 9 * * *", instruction="x")
        new = scheduler.create(name="new", cron="0 9 * * *", instruction="x")
        await _settle()
        await sync.once()
        assert len(scheduler.list()) == 2  # still unreachable: nothing forgotten

        def _back(self, **_):
            self._mode, self._collection = "mongo", database

        monkeypatch.setattr(ScheduleStore, "_init_mongo", _back)
        database.refuse = True
        await sync.once()
        database.refuse = False
        await sync.once()
        assert set(database.docs) == {"old", new.job_id}
        assert {(j.name, j.enabled) for j in scheduler.list()} == {("daily", False), ("new", True)}
    finally:
        scheduler.shutdown()


@pytest.mark.anyio
async def test_an_unreachable_database_forgets_no_schedule(pair):
    rows, _, worker = pair
    sync = ScheduleSync(worker)
    worker.create(name="daily", cron="0 9 * * *", instruction="x")
    await _settle()
    await sync.once()
    rows.down = True
    await sync.once()
    assert len(worker.list()) == 1


@pytest.mark.anyio
async def test_a_one_time_job_that_just_ran_does_not_come_back(pair):
    rows, _, worker = pair
    job = worker.create(name="once", cron="* * * * *", instruction="x", run_once=True)
    await _settle()
    stale = dict(rows.rows[job.job_id])
    worker._fire(job.job_id)
    await _settle()
    rows.rows[job.job_id] = stale  # its removal has not reached the store yet
    await ScheduleSync(worker).once()
    assert worker.list() == []


@pytest.mark.anyio
async def test_a_job_that_runs_keeps_the_pause_set_elsewhere(pair):
    rows, web, worker = pair
    job = web.create(name="daily", cron="0 9 * * *", instruction="x")
    await _settle()
    await ScheduleSync(worker).once()
    web.toggle(job.job_id, enabled=False)
    await _settle()
    worker._fire(job.job_id)  # has not read the pause yet
    await _settle()
    row = rows.rows[job.job_id]
    assert row["enabled"] is False and row["run_count"] == 1


def test_recording_a_run_changes_nothing_else_of_the_row(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_BACKEND", "sqlite")
    monkeypatch.setenv("SQLITE_DB_PATH", str(tmp_path / "s.db"))
    store = ScheduleStore()
    store.upsert({"job_id": "j1", "enabled": False, "run_count": 0})
    store.record_run("j1", "now", 3, 0)
    store.record_run("gone", "now", 1, 0)
    rows = {r["job_id"]: r for r in store.load_all()}
    assert rows["j1"] == {"job_id": "j1", "enabled": False, "run_count": 3, "last_run": "now",
                          "fail_count": 0}
    assert "gone" not in rows


# ── The worker itself ─────────────────────────────────────────────────────────


@pytest.fixture
def quick(monkeypatch):
    async def quiet(**_):
        return None

    monkeypatch.setattr(worker_duties, "_report", quiet)
    monkeypatch.setattr(worker_duties, "_LOOK_EVERY_S", 0.01)


@pytest.mark.anyio
async def test_a_stopping_worker_finishes_its_tasks_and_starts_none(quick, monkeypatch):
    left = [{"t1"}, {"t1"}, set()]
    held = []

    def running():
        held.append(deploy_hold.active())
        return left.pop(0) if len(left) > 1 else left[0]

    monkeypatch.setattr(deploy_hold, "running", running)
    assert await worker_duties.finish_running_tasks(30) is True
    assert len(held) == 3 and all(held)


@pytest.mark.anyio
async def test_a_stopping_worker_does_not_wait_for_ever(quick, monkeypatch):
    monkeypatch.setattr(deploy_hold, "running", lambda: {"t1"})
    began = time.monotonic()
    assert await worker_duties.finish_running_tasks(0.1) is False
    assert await worker_duties.finish_running_tasks(0) is False
    assert time.monotonic() - began < 2


@pytest.mark.anyio
@pytest.mark.parametrize("note,status,words", [
    (None, "fail", "No task worker"),
    ({"age": 600, "agents": 2}, "fail", "silent for 10 min"),
    ({"age": 5, "agents": 0}, "warn", "none of its agents"),
    ({"age": 5, "agents": 2, "running": 1}, "pass", "running 1 task"),
    ({"age": 5, "agents": 2, "finishing": True}, "pass", "before an update"),
])
async def test_a_silent_worker_is_reported(monkeypatch, note, status, words):
    async def read():
        return note and {**note, "at": time.time() - note["age"]}

    monkeypatch.setattr(worker_status, "read", read)
    got = await worker_status.health()
    assert got[0] == status and words in got[1]


@pytest.mark.anyio
async def test_the_report_is_what_the_web_process_reads(monkeypatch):
    rows = {}

    class _Settings:
        async def update_one(self, query, change, upsert=False):
            rows[query["key"]] = change["$set"]

        async def find_one(self, query):
            return rows.get(query["key"])

    monkeypatch.setattr("db.get_store", lambda: type("S", (), {"app_settings": _Settings()})())
    monkeypatch.setattr(worker_status, "_agents_available", lambda: 1)
    assert await worker_status.read() is None
    await worker_status.report()
    assert (await worker_status.health())[0] == "pass"


@pytest.mark.anyio
async def test_the_worker_cleans_up_its_own_task_folders(monkeypatch):
    from services import disk_guard, worker_duties

    started = asyncio.Event()

    async def _guard():
        started.set()

    monkeypatch.setattr(disk_guard, "disk_guard_loop", _guard)
    duties = worker_duties.start(AgentScheduler())
    try:
        await asyncio.wait_for(started.wait(), 5)
    finally:
        for duty in duties:
            duty.cancel()
