"""A merge is deployed by the running build, once none of its tasks run any more."""
from __future__ import annotations

import logging
import time
from types import SimpleNamespace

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
        self.saved: dict = {}
        self.disk_full, self.dies_at_hook = False, False
        self.running: set[str] = set()

    async def read_overrides(self) -> dict[str, str]:
        if self.switch is None:
            raise ConnectionError("storage is down")
        return self.switch

    async def load(self) -> dict:
        return dict(self.saved)

    async def save(self, **note) -> None:
        if self.disk_full:
            raise OSError("quota exceeded")
        self.saved = note

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(200, text=self.master) if self.master else httpx.Response(500)
        assert (request.method, str(request.url)) == ("POST", HOOK)
        assert self.saved["asked"] == self.master  # the next build must be able to know
        if self.dies_at_hook:
            raise KeyboardInterrupt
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


async def test_a_merge_after_a_rollback_survives_a_restart(world):
    world.live = world.master = NEW
    await QuietDeploy().check()
    world.live = OLD  # rolled back
    back = QuietDeploy()
    await back.check()
    world.master, world.running = NEWER, {"t1"}
    await _rounds(world, back, 3)
    world.running = set()
    await _rounds(world, QuietDeploy(), 2)  # the app restarted while the merge was waiting
    assert world.fired == [NEWER]


async def test_a_merge_that_lands_before_the_rolled_back_build_looks_is_deployed(world):
    world.live = world.master = NEW
    await QuietDeploy().check()
    world.live, world.master = OLD, NEWER
    await _rounds(world, QuietDeploy(), 2)
    assert world.fired == [NEWER]


OLDEST = "9" * 40


async def test_a_first_start_behind_master_still_deploys_the_next_merge_after_a_restart(world):
    world.master = NEW  # skipped: nobody knows why this build is behind
    await _rounds(world, QuietDeploy(), 3)
    await _rounds(world, QuietDeploy(), 3)
    assert world.fired == []
    world.master = NEWER
    await _rounds(world, QuietDeploy(), 2)
    assert world.fired == [NEWER]


async def test_a_build_that_crashed_at_start_stays_away_after_a_rollback_further_back(world):
    deploy = QuietDeploy()
    await deploy.check()
    world.master = NEW
    await _rounds(world, deploy, 1)
    assert world.fired == [NEW]
    world.fired.clear()
    world.live = OLDEST  # NEW never made its first check
    await _rounds(world, QuietDeploy(), 5)
    await _rounds(world, QuietDeploy(), 5)
    assert world.fired == []
    world.master = NEWER
    await _rounds(world, QuietDeploy(), 2)
    assert world.fired == [NEWER]


async def test_a_rollback_made_while_the_switch_was_off_stays(world):
    await QuietDeploy().check()
    on, world.switch = world.switch, {}
    await QuietDeploy().check()
    world.live, world.master, world.switch = NEW, NEWER, on  # the host deployed NEWER, and it was rolled back
    await _rounds(world, QuietDeploy(), 5)
    assert world.fired == []


@pytest.mark.parametrize("rolled_back", [False, True])
async def test_off_and_on_again_keeps_what_this_build_knows(world, rolled_back):
    if rolled_back:
        world.live = world.master = NEW
        await QuietDeploy().check()
        world.live = OLD
    deploy = QuietDeploy()
    await deploy.check()
    on, world.switch = world.switch, {}
    await deploy.check()
    assert not world.saved
    world.switch = on
    await deploy.check()
    world.master, world.running = NEWER, {"t1"}
    await deploy.check()
    world.running = set()
    await _rounds(world, QuietDeploy(), 2)  # a restart while the merge waits
    assert world.fired == [NEWER]


async def test_the_repeat_also_takes_over_a_merge_that_waits_after_a_rollback(world):
    world.live = world.master = NEW
    await QuietDeploy().check()
    world.live = OLD
    deploy = QuietDeploy()
    await deploy.check()
    assert not deploy.follows_master
    world.master, world.running = NEWER, {"t1"}
    await deploy.check()
    assert deploy.follows_master


async def test_a_build_that_died_while_asking_asks_again_but_not_for_ever(world, caplog):
    await QuietDeploy().check()
    world.master, world.dies_at_hook = NEW, True
    with pytest.raises(KeyboardInterrupt):
        await QuietDeploy().check()
    world.dies_at_hook = False
    await _rounds(world, QuietDeploy(), 2)
    assert world.fired == [NEW]
    world.fired.clear()
    world.saved = {"live": OLD}
    world.dies_at_hook = True
    for _ in range(MAX_REQUESTS):
        with pytest.raises(KeyboardInterrupt):
            await QuietDeploy().check()
    world.dies_at_hook = False
    await _rounds(world, QuietDeploy(), 5)
    assert world.fired == [] and "ended this app" in caplog.text


@pytest.mark.parametrize("answer", [200, 403])
async def test_a_store_that_cannot_be_written_does_not_keep_the_tasks_waiting(world, answer, caplog):
    deploy = QuietDeploy()
    await deploy.check()
    world.master, world.disk_full, world.hook_answer = NEW, True, answer
    await _rounds(world, deploy, 30)
    assert world.fired == []  # the next build could not know about the request
    assert not deploy_hold.active() and "gave up" in caplog.text


async def test_each_merge_gets_its_own_requests(world):
    deploy = QuietDeploy()
    await deploy.check()
    world.master, world.hook_answer = NEW, 403
    await _rounds(world, deploy, MAX_REQUESTS - 1)
    world.master = NEWER
    await _rounds(world, deploy, 10)
    assert world.fired.count(NEWER) == MAX_REQUESTS


async def test_a_short_storage_error_neither_frees_the_tasks_nor_restarts_the_wait(world):
    deploy = QuietDeploy()
    await deploy.check()
    world.master, world.running = NEW, {"t1"}
    await _rounds(world, deploy, 50)
    switch, world.switch = world.switch, None
    await _rounds(world, deploy, 1)
    assert deploy_hold.active()
    world.switch = switch
    await _rounds(world, deploy, 11)
    assert world.fired == [NEW]


async def test_after_a_long_outage_the_tasks_started_meanwhile_get_their_time(world):
    deploy = QuietDeploy()
    await deploy.check()
    world.master, world.running = NEW, {"t1"}
    await deploy.check()
    world.master = ""
    await _rounds(world, deploy, 90)
    world.master, world.running = NEW, {"t2"}
    await _rounds(world, deploy, 30)
    assert world.fired == []


async def test_switched_off_while_a_merge_waits_the_repeat_takes_over(world, monkeypatch):
    monkeypatch.setattr(deploy_catchup, "deployed_commit", lambda: world.live)
    monkeypatch.setattr(deploy_catchup.control_overrides, "read_overrides", world.read_overrides)
    monkeypatch.setenv("DEPLOY_WAIT_FOR_TASKS", "true")
    monkeypatch.setattr(deploy_catchup, "_call_hook", _accept(world))
    world.running = {"t1"}
    rounds = 0

    async def sleep(_seconds: float) -> None:
        nonlocal rounds
        rounds, world.now = rounds + 1, world.now + 120
        if rounds == 2:
            world.master = NEW
        if rounds == 4:
            world.switch = {}
            monkeypatch.setenv("DEPLOY_WAIT_FOR_TASKS", "false")
        if rounds == 20:
            raise KeyboardInterrupt

    _replace_sleep(monkeypatch, sleep)
    with pytest.raises(KeyboardInterrupt):
        await deploy_catchup.deploy_catchup_loop()
    assert world.fired == [NEW]


@pytest.mark.parametrize("disk_full", [False, True])
async def test_while_switched_off_the_loop_clears_the_note_and_still_repeats(world, monkeypatch, disk_full):
    monkeypatch.setattr(deploy_catchup, "deployed_commit", lambda: world.live)
    monkeypatch.setattr(deploy_catchup.control_overrides, "read_overrides", world.read_overrides)
    monkeypatch.setenv("DEPLOY_WAIT_FOR_TASKS", "false")
    monkeypatch.setattr(deploy_catchup, "_call_hook", _accept(world))
    world.switch, world.saved, world.disk_full = {}, {"live": NEWER}, disk_full
    rounds = 0

    async def sleep(_seconds: float) -> None:
        nonlocal rounds
        rounds, world.now = rounds + 1, world.now + 120
        if rounds == 2:
            world.master = NEW
        if rounds == 20:
            raise KeyboardInterrupt

    _replace_sleep(monkeypatch, sleep)
    with pytest.raises(KeyboardInterrupt):
        await deploy_catchup.deploy_catchup_loop()
    assert world.fired == [NEW] and bool(world.saved) is disk_full


def _replace_sleep(monkeypatch, sleep) -> None:
    """In this module only: tasks that other tests left behind sleep on the same event loop."""
    monkeypatch.setattr(deploy_catchup, "asyncio", SimpleNamespace(sleep=sleep))


def _accept(world: _World):
    async def call(*_args) -> bool:
        world.fired.append(world.master)
        return True
    return call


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
    await quiet_deploy._save(live=OLD, asked=NEW, tries=1)
    await quiet_deploy._save(live=NEW)
    assert await quiet_deploy._load() == {"live": NEW}  # the whole note is replaced


@pytest.mark.parametrize("on", [True, False])
async def test_the_repeat_runs_only_while_switched_off(monkeypatch, on):
    """Switched off, the other one is called too, but only clears its note (see above)."""
    used: list[str] = []

    async def note(name: str) -> bool:
        used.append(name)
        return False

    async def stop(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setenv("DEPLOY_WAIT_FOR_TASKS", str(on))
    monkeypatch.setattr(QuietDeploy, "check", lambda self: note("quiet"))
    monkeypatch.setattr(deploy_catchup.DeployCatchup, "check", lambda self: note("catchup"))
    _replace_sleep(monkeypatch, stop)
    with pytest.raises(KeyboardInterrupt):
        await deploy_catchup.deploy_catchup_loop()
    assert used == (["quiet"] if on else ["quiet", "catchup"])
