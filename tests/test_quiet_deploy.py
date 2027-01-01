"""A merge is deployed by the running build, once none of its tasks run any more."""
from __future__ import annotations

import logging
import time

import httpx
import pytest

from packages.config import settings
from services import deploy_catchup, quiet_deploy
from services.deploy_catchup import GRACE_SECONDS, MAX_REQUESTS
from services.quiet_deploy import QuietDeploy
from tasks import deploy_hold, run_lease

pytestmark = pytest.mark.anyio

OLD, NEW, NEWER = "a" * 40, "b" * 40, "c" * 40
HOOK = "https://hook.test/api/deploy-hooks/id/secret-part"


class _World:
    """Master, the host, the clock, the saved document and the running tasks."""

    def __init__(self) -> None:
        self.live, self.master, self.hook_answer = OLD, OLD, 200
        self.now, self.fired = 1000.0, []
        self.switch: dict[str, str] | None = {"DEPLOY_WAIT_FOR_TASKS": "true"}
        self.saved: dict[str, str] = {}
        self.running: set[str] = set()

    async def read_overrides(self) -> dict[str, str]:
        if self.switch is None:
            raise ConnectionError("storage is down")
        return self.switch

    async def load(self) -> dict[str, str]:
        return dict(self.saved)

    async def save(self, live: str, asked: str) -> None:
        self.saved = {"live": live, "asked": asked}

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(200, text=self.master) if self.master else httpx.Response(500)
        assert (request.method, str(request.url)) == ("POST", HOOK)
        assert self.saved["asked"] == self.master  # the next build must be able to know
        self.fired.append(self.master)
        return httpx.Response(self.hook_answer)


@pytest.fixture
def world(monkeypatch) -> _World:
    w = _World()
    real = httpx.AsyncClient
    monkeypatch.setattr(quiet_deploy.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(w.handle), **kw))
    monkeypatch.setattr(time, "monotonic", lambda: w.now)
    monkeypatch.setattr(quiet_deploy, "deployed_commit", lambda: w.live)
    monkeypatch.setattr(quiet_deploy.control_overrides, "read_overrides", w.read_overrides)
    monkeypatch.setattr(quiet_deploy, "_load", w.load)
    monkeypatch.setattr(quiet_deploy, "_save", w.save)
    monkeypatch.setattr(deploy_hold, "running", lambda: w.running)
    monkeypatch.setattr(settings, "gh_pat", "test-pat")
    monkeypatch.setenv("AGENCY_DEPLOY_HOOK_SECRET_URL", HOOK)
    monkeypatch.delenv("DEPLOY_MAX_WAIT_MINUTES", raising=False)
    deploy_hold.release()
    yield w
    deploy_hold.release()


async def _rounds(world: _World, deploy: QuietDeploy, minutes: int) -> None:
    for _ in range(minutes):
        await deploy.check()
        world.now += 60


async def test_a_merge_waits_for_the_running_task(world):
    deploy = QuietDeploy()
    await deploy.check()
    assert not deploy_hold.active()
    world.master, world.running = NEW, {"t1"}
    await _rounds(world, deploy, 20)
    assert world.fired == [] and deploy_hold.active()
    world.running = set()
    await _rounds(world, deploy, 3)
    assert world.fired == [NEW]
    assert deploy_hold.active()  # nothing starts while the host builds


async def test_merges_that_arrive_meanwhile_go_out_together_and_do_not_extend_the_wait(world):
    deploy = QuietDeploy()
    await deploy.check()
    world.master, world.running = NEW, {"t1"}
    await _rounds(world, deploy, 50)
    world.master = NEWER
    await _rounds(world, deploy, 9)
    assert world.fired == []
    await _rounds(world, deploy, 3)
    assert world.fired == [NEWER]  # an hour after the first merge, not after the second


async def test_without_a_merge_nothing_is_held_or_asked(world):
    await _rounds(world, QuietDeploy(), 100)
    assert world.fired == [] and not deploy_hold.active()


@pytest.mark.parametrize("switch", [None, {}, {"DEPLOY_WAIT_FOR_TASKS": "false"}])
async def test_an_unreadable_or_switched_off_switch_deploys_nothing_and_frees_the_tasks(world, switch):
    deploy = QuietDeploy()
    await deploy.check()
    world.master, world.running = NEW, {"t1"}
    await deploy.check()
    assert deploy_hold.active()
    world.switch, world.running = switch, set()
    await _rounds(world, deploy, 100)
    assert world.fired == [] and not deploy_hold.active()


async def test_a_refusing_host_is_asked_a_few_times_and_the_tasks_go_on(world, caplog):
    world.hook_answer = 403
    deploy = QuietDeploy()
    await deploy.check()
    world.master = NEW
    with caplog.at_level(logging.DEBUG):
        await _rounds(world, deploy, 30)
    assert world.fired == [NEW] * MAX_REQUESTS
    assert not deploy_hold.active() and "gave up" in caplog.text and "secret-part" not in caplog.text
    world.master, world.hook_answer = NEWER, 200
    await _rounds(world, deploy, 2)
    assert world.fired[-1] == NEWER


async def test_a_failed_build_frees_the_tasks_and_is_not_repeated(world, caplog):
    deploy = QuietDeploy()
    await deploy.check()
    world.master = NEW
    await _rounds(world, deploy, GRACE_SECONDS // 60)
    assert world.fired == [NEW] and deploy_hold.active()
    await _rounds(world, deploy, 30)
    assert world.fired == [NEW] and not deploy_hold.active()
    assert "did not go live" in caplog.text
    world.master, world.running = NEWER, {"t1"}
    await _rounds(world, deploy, 5)
    assert world.fired == [NEW]  # the next merge waits for the tasks again
    world.running = set()
    await _rounds(world, deploy, 1)
    assert world.fired == [NEW, NEWER]


async def test_a_merge_during_the_build_is_deployed_by_the_next_build(world):
    deploy = QuietDeploy()
    await deploy.check()
    world.master = NEW
    await deploy.check()
    world.live, world.master = NEW, NEWER  # the new build starts already behind
    await _rounds(world, QuietDeploy(), 2)
    assert world.fired == [NEW, NEWER]


async def test_a_restart_of_the_same_build_still_deploys_the_waiting_merge(world):
    await QuietDeploy().check()
    world.master = NEW
    await QuietDeploy().check()
    assert world.fired == [NEW]


@pytest.mark.parametrize("settled", [True, False])
async def test_a_rollback_stays_until_the_next_merge(world, settled):
    deploy = QuietDeploy()
    await deploy.check()
    world.master = NEW
    await deploy.check()
    if settled:  # the new build ran before it was rolled back
        world.live = NEW
        await QuietDeploy().check()
    world.live = OLD
    back = QuietDeploy()
    await _rounds(world, back, 100)
    assert world.fired == [NEW] and not deploy_hold.active()
    world.master = NEWER
    await _rounds(world, back, 2)
    assert world.fired == [NEW, NEWER]


async def test_a_hold_ends_by_itself_when_the_check_stops(world):
    deploy = QuietDeploy()
    await deploy.check()
    world.master, world.running = NEW, {"t1"}
    await deploy.check()
    world.master = ""  # GitHub stops answering
    await _rounds(world, deploy, 6)
    assert not deploy_hold.active()


async def test_a_held_task_is_neither_claimed_nor_lost(tmp_path, monkeypatch):
    from db.sqlite_store import SQLiteStore
    from tasks.models import Task
    from tasks.store import TaskStore

    store = TaskStore(SQLiteStore(str(tmp_path / "t.db")))
    task = Task(title="t", goal="g", owner_id="o", created_by="o", pending_agent_run=True)
    await store.create(task)
    deploy_hold.hold(60)
    try:
        assert await run_lease.claim_task_run_token(store, task.task_id) is None
        assert deploy_hold.running() == set()
        assert [t.task_id for t in await store.list_pending(limit=5)] == [task.task_id]
    finally:
        deploy_hold.release()
    assert await run_lease.claim_task_run_token(store, task.task_id)
    assert deploy_hold.running() == {task.task_id}
    await run_lease.release_task_run(store, task.task_id)
    assert deploy_hold.running() == set()


def test_the_dispatcher_offers_no_slot_while_a_deploy_waits():
    from tasks.dispatcher import TaskDispatcher

    dispatcher = TaskDispatcher.__new__(TaskDispatcher)
    dispatcher.max_concurrency, dispatcher._running, dispatcher._poll_count = 2, {}, 1
    assert dispatcher._free_slots(0) == 2
    deploy_hold.hold(60)
    try:
        assert dispatcher._free_slots(0) == 0
    finally:
        deploy_hold.release()


async def test_the_note_for_the_next_build_survives_in_the_settings_store(tmp_path, monkeypatch):
    import db
    from db.sqlite_store import SQLiteStore

    store = SQLiteStore(str(tmp_path / "s.db"))
    monkeypatch.setattr(db, "get_store", lambda: store)
    assert await quiet_deploy._load() == {}
    await quiet_deploy._save(OLD, NEW)
    await quiet_deploy._save(OLD, NEWER)
    assert await quiet_deploy._load() == {"live": OLD, "asked": NEWER}


@pytest.mark.parametrize("on", [True, False])
async def test_the_loop_uses_one_way_only(monkeypatch, on):
    used: list[str] = []

    async def note(name: str) -> bool:
        used.append(name)
        raise KeyboardInterrupt

    monkeypatch.setenv("DEPLOY_WAIT_FOR_TASKS", str(on))
    monkeypatch.setattr(QuietDeploy, "check", lambda self: note("quiet"))
    monkeypatch.setattr(deploy_catchup.DeployCatchup, "check", lambda self: note("catchup"))
    with pytest.raises(KeyboardInterrupt):
        await deploy_catchup.deploy_catchup_loop()
    assert used == ["quiet" if on else "catchup"]
