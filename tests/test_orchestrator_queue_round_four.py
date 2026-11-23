"""CodeRabbit round four findings on the durable orchestrator queue (PR 2017)."""
from __future__ import annotations

import asyncio
from typing import Callable

import pytest

from packages.config import control_overrides
from packages.runs.lease import RunLease, remaining_s, run_lease_key
from packages.runs.models import RunState
from packages.runs.store import RunStore
from packages.storage.sqlite import SQLiteStore
from services import orchestrator_queue as oq
from services import orchestrator_queue_durable as durable
from services.orchestrator_queue import OrchestratorQueue
from services.orchestrator_queue_durable import DurableLedger, RecordOutcome

KIND = "round4_kind"
_FAKE_TOKEN = "-".join(("placeholder", "credential"))  # not a literal keyword value: keeps bandit B106 quiet


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_QUEUE_DURABLE", "true")  # durability is opt in; these tests cover it on
    monkeypatch.setattr(oq.runs_settings, "orchestrator_queue_durable", lambda: True)
    monkeypatch.setattr(durable, "_REGISTRY", {})
    yield
    control_overrides.apply_overrides({})


async def _until(cond: Callable[[], bool], timeout: float = 5.0) -> bool:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if cond():
            return True
        await asyncio.sleep(0.01)
    return cond()


# ── follow-up 4664163720: the first insert is not an admission once the lease moved on ──

async def test_a_claimant_whose_lease_moved_on_during_the_created_event_is_not_admitted():
    store, lease = RunStore(), RunLease()
    reached, gate = asyncio.Event(), asyncio.Event()
    real_append = store.append_event
    first = {"pending": True}

    async def pausing_append(run_id, kind, *a, **kw):
        if kind == "created" and first["pending"]:
            first["pending"] = False
            reached.set()
            await gate.wait()
        return await real_append(run_id, kind, *a, **kw)

    store.append_event = pausing_append
    a = DurableLedger(store, lease, holder="a")
    b = DurableLedger(store, lease, holder="b")
    task = asyncio.create_task(a.record("first-insert", (KIND, {})))
    await asyncio.wait_for(reached.wait(), 5)
    # A inserted its record under token 1 and is paused writing the created event; its lease
    # lapses and B takes over with token 2.
    await lease.release(run_lease_key("first-insert"), "a", a._tokens["first-insert"])
    assert await b.record("first-insert", (KIND, {})) is RecordOutcome.CLAIMED
    gate.set()
    assert await asyncio.wait_for(task, 5) is RecordOutcome.HELD_ELSEWHERE
    assert "first-insert" not in a._tokens
    rec = await store.get("first-insert")
    assert rec.lease_token == b._tokens["first-insert"] == 2


# ── follow-up 4664168325: a cancelled settle keeps the completion pending ─────────

def _db_queue(db) -> OrchestratorQueue:
    return OrchestratorQueue(max_concurrent=2, store=RunStore(db), lease=RunLease(db))


async def test_stopping_during_the_settle_backoff_keeps_the_lease_so_the_job_is_not_rerun(
        tmp_path, monkeypatch):
    monkeypatch.setattr(durable, "_SETTLE_BACKOFF_S", 30.0)
    db = SQLiteStore(str(tmp_path / "s.sqlite"))
    calls: list[str] = []
    qa = _db_queue(db)
    down = {"on": False, "failed": asyncio.Event()}
    real_get = qa._store.get

    async def flaky_get(*args, **kwargs):
        if down["on"]:
            down["failed"].set()
            raise RuntimeError("store down")
        return await real_get(*args, **kwargs)

    qa._store.get = flaky_get

    async def job(run_id: str) -> str:
        calls.append(run_id)
        down["on"] = True
        return "ok"

    durable.register_job_kind(KIND, lambda p, rid: (job, (rid,), {}))
    assert await qa.enqueue("R", job, "R", durable_job=(KIND, {})) is True
    await qa.start()
    await asyncio.wait_for(down["failed"].wait(), 5)  # the first write failed: the settle is backing off
    await qa.stop()  # cancels the task inside the backoff; the store is still down
    assert "R" in qa._ledger._pending
    qb = _db_queue(db)
    await qb.start()
    for _ in range(100):
        if qb.queue_depth == 0 and qb.active_count == 0:
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.2)
    assert calls == ["R"]
    for q in (qa, qb):
        if q._lease_task is not None:
            q._lease_task.cancel()
    await qb.stop()


# ── follow-up 4664181090: a release never reaches a lease it did not take ─────────

async def test_a_cancel_before_a_token_exists_does_not_release_a_concurrent_enqueues_lease():
    store, lease = RunStore(), RunLease()
    durable.register_job_kind(KIND, lambda p, rid: (asyncio.sleep, (0,), {}))
    from tests.test_orchestrator_queue_round_three import _seed
    await _seed(store, "c", RunState.QUEUED, None, created_at=1.0)
    q = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    key = run_lease_key("c")
    real_acquire, real_release = lease.acquire, lease.release
    acquiring, release_started, release_gate = asyncio.Event(), asyncio.Event(), asyncio.Event()
    releases: list[int | None] = []
    calls = {"acquire": 0}

    async def acquire(k, *a, **kw):
        calls["acquire"] += 1
        if calls["acquire"] == 1:
            acquiring.set()
            await asyncio.Event().wait()  # cancelled here: no token was ever obtained
        return await real_acquire(k, *a, **kw)

    async def release(k, holder, token=None):
        releases.append(token)
        release_started.set()
        await release_gate.wait()
        return await real_release(k, holder, token)

    lease.acquire, lease.release = acquire, release
    task = asyncio.create_task(q.reconcile())
    await asyncio.wait_for(acquiring.wait(), 5)
    task.cancel()
    await asyncio.wait({task}, timeout=1)  # a release of the cancelled claim, if any, is still in flight
    enqueue = asyncio.create_task(q.enqueue("c", asyncio.sleep, 0, durable_job=(KIND, {})))
    await asyncio.wait({enqueue}, timeout=1)
    release_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.wait_for(enqueue, 5) is True
    await asyncio.sleep(0.05)
    assert releases == []  # no tokenless release was issued
    doc = await real_acquire(key, "someone-else", 30.0, "c")
    assert doc is None  # the enqueue's lease is still held
    assert remaining_s(await lease.current(key)) > 0


async def test_a_claim_cancelled_after_its_token_keeps_the_reservation_until_the_release_ends():
    store, lease = RunStore(), RunLease()
    durable.register_job_kind(KIND, lambda p, rid: (asyncio.sleep, (0,), {}))
    from tests.test_orchestrator_queue_round_three import _seed
    await _seed(store, "d", RunState.QUEUED, None, created_at=1.0)
    q = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    real_release, real_get = lease.release, store.get
    reading, release_started, release_gate = asyncio.Event(), asyncio.Event(), asyncio.Event()
    state = {"gets": 0}

    async def get(run_id):
        state["gets"] += 1
        if state["gets"] == 1:
            reading.set()
            await asyncio.Event().wait()
        return await real_get(run_id)

    async def release(k, holder, token=None):
        release_started.set()
        await release_gate.wait()
        return await real_release(k, holder, token)

    store.get, lease.release = get, release
    task = asyncio.create_task(q.reconcile())
    await asyncio.wait_for(reading.wait(), 5)
    task.cancel()
    await asyncio.wait_for(release_started.wait(), 5)
    assert "d" in q._claimed  # still reserved while the release runs
    assert await q.enqueue("d", asyncio.sleep, 0, durable_job=(KIND, {})) is False
    release_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "d" not in q._claimed


# ── follow-up 4664299691: a cancelled record releases its claim ───────────────────

async def test_a_cancelled_record_releases_its_lease_and_token():
    store, lease = RunStore(), RunLease()
    reached, gate = asyncio.Event(), asyncio.Event()
    real_get = store.get

    async def pausing_get(run_id):
        reached.set()
        await gate.wait()
        return await real_get(run_id)

    store.get = pausing_get
    ledger = DurableLedger(store, lease, holder="h")
    task = asyncio.create_task(ledger.record("cancelled-record", (KIND, {})))
    await asyncio.wait_for(reached.wait(), 5)
    assert "cancelled-record" in ledger._tokens
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ledger._tokens == {}
    assert remaining_s(await lease.current(run_lease_key("cancelled-record"))) == 0


# ── follow-up 4664299702: still_owns uses the TTL the lease was granted with ──────

async def test_still_owns_ignores_a_ttl_raised_after_the_last_renewal(monkeypatch):
    monkeypatch.setattr(durable.runs_settings, "lease_ttl_s", lambda: 12)
    monkeypatch.setattr(durable.runs_settings, "lease_renew_s", lambda: 4)
    clock = {"t": 1000.0}
    monkeypatch.setattr(durable, "_monotonic", lambda: clock["t"])
    ledger = DurableLedger(RunStore(), RunLease(), holder="h")
    assert await ledger.record("ttl-run", (KIND, {})) is RecordOutcome.CLAIMED
    monkeypatch.setattr(durable.runs_settings, "lease_ttl_s", lambda: 600)  # a live control, raised later
    clock["t"] += 9  # past the 12 s grant minus one renew interval; far inside the new 600 s setting
    assert ledger.still_owns("ttl-run") is False


# ── follow-up 4664338734: the reconcile scan continues across passes ───────────────

async def test_reconcile_reaches_an_old_record_behind_more_held_records_than_one_pass_scans(monkeypatch):
    from tests.test_orchestrator_queue_round_three import KIND as SEEDED_KIND, _seed
    monkeypatch.setattr(durable, "_SCAN_LIMIT", 5)
    monkeypatch.setattr(durable, "_SCAN_PAGES", 2)  # one pass sees the 10 newest records per state
    store, lease = RunStore(), RunLease()
    durable.register_job_kind(SEEDED_KIND, lambda p, rid: (asyncio.sleep, (0,), {}))
    await _seed(store, "old-recoverable", RunState.QUEUED, None, created_at=1.0)
    held = {f"held-{i:02d}" for i in range(12)}
    for i, run_id in enumerate(sorted(held)):
        await _seed(store, run_id, RunState.QUEUED, None, created_at=100.0 + i)
    ledger = DurableLedger(store, lease, holder="h")
    assert await ledger.reconcile(skip=held) == []  # the first pass is filled by held records
    assert [c.run_id for c in await ledger.reconcile(skip=held)] == ["old-recoverable"]


# ── follow-up 4664346048: renewals run concurrently, a lost lease cancels its task at once ──

async def test_hanging_renewals_of_three_leases_are_all_fenced_in_one_renew_interval(monkeypatch):
    monkeypatch.setattr(durable.runs_settings, "lease_ttl_s", lambda: 12)
    monkeypatch.setattr(durable.runs_settings, "lease_renew_s", lambda: 0.3)
    clock = {"t": 1000.0}
    monkeypatch.setattr(durable, "_monotonic", lambda: clock["t"])
    store, lease = RunStore(), RunLease()
    cancelled: list[str] = []

    async def job(run_id: str) -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.append(run_id)
            raise

    durable.register_job_kind(KIND, lambda p, rid: (job, (rid,), {}))
    q = OrchestratorQueue(max_concurrent=3, store=store, lease=lease)
    ids = ["h1", "h2", "h3"]
    for run_id in ids:
        assert await q.enqueue(run_id, job, run_id, durable_job=(KIND, {})) is True
    await q.start()
    q._lease_task.cancel()  # the test drives the lease passes itself
    assert await _until(lambda: all(q.is_active(r) for r in ids))
    inflight = {"now": 0, "peak": 0}

    async def hanging(*a, **kw):
        inflight["now"] += 1
        inflight["peak"] = max(inflight["peak"], inflight["now"])
        clock["t"] += 20  # the call outlasts the safe window of every lease
        try:
            await asyncio.sleep(3600)
        finally:
            inflight["now"] -= 1

    lease.renew = hanging
    loop = asyncio.get_running_loop()
    began = loop.time()
    await q._maintain()
    elapsed = loop.time() - began
    assert inflight["peak"] == 3, "the renewals ran one after another"
    assert elapsed < 0.3 * 2, f"a pass of three hanging renewals took {elapsed:.2f}s"
    assert await _until(lambda: sorted(cancelled) == ids)
    await q.stop()


# ── follow-up 4664299723: a start cancelled during reconcile can be started again ──

async def test_a_start_cancelled_during_reconcile_leaves_the_queue_startable():
    q = OrchestratorQueue(max_concurrent=2, store=RunStore(), lease=RunLease())
    reached = asyncio.Event()
    real_reconcile = q.reconcile

    async def hanging_reconcile():
        reached.set()
        await asyncio.Event().wait()

    q.reconcile = hanging_reconcile
    task = asyncio.create_task(q.start())
    await asyncio.wait_for(reached.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert q._running is False
    q.reconcile = real_reconcile
    await q.start()
    assert q._running is True and q._lease_task is not None  # a restart creates the lease loop
    await q.stop()


# ── follow-up 4664299750: a waiting entry cannot replace the task that owns a run id ──

async def test_enqueue_and_wait_refuses_a_run_id_that_is_already_active():
    store, lease = RunStore(), RunLease()
    release = asyncio.Event()

    async def job(run_id: str) -> str:
        await release.wait()
        return "ok"

    durable.register_job_kind(KIND, lambda p, rid: (job, (rid,), {}))
    q = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    assert await q.enqueue("dup", job, "dup", durable_job=(KIND, {})) is True
    await q.start()
    assert await _until(lambda: q.is_active("dup"))
    task, entry = q._active["dup"], q._running_entries["dup"]
    with pytest.raises(RuntimeError):
        await asyncio.wait_for(q.enqueue_and_wait("dup", job, "dup"), 5)
    assert q._active["dup"] is task and q._running_entries["dup"] is entry and entry.durable
    assert q.queue_depth == 0
    release.set()
    assert await _until(lambda: q.active_count == 0)
    assert "dup" not in q._claimed
    await q.stop()


# ── follow-up 4664299746: a start that was not recorded is redispatched as a fresh queued run ──

async def test_a_start_that_committed_but_was_not_recorded_is_rolled_back_to_queued():
    store, lease = RunStore(), RunLease()
    calls: list[tuple[str, bool]] = []

    async def job(run_id: str, resumed: bool = False) -> None:
        calls.append((run_id, resumed))

    durable.register_job_kind(KIND, lambda p, rid: (job, (rid,), {}))
    real_append, real_get = store.append_event, store.get
    outage = {"gets": 0, "fired": False}

    async def append(run_id, kind, data=None, actor=None):
        if kind == "state_changed" and (data or {}).get("to") == "running" and not outage["fired"]:
            outage["fired"], outage["gets"] = True, 2  # the store drops right after the RUNNING update committed
            raise RuntimeError("event store down")
        return await real_append(run_id, kind, data, actor)

    async def get(run_id):
        if outage["gets"] > 0:
            outage["gets"] -= 1
            raise RuntimeError("store down")
        return await real_get(run_id)

    store.append_event, store.get = append, get
    qa = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    assert await qa.enqueue("S", job, "S", durable_job=(KIND, {})) is True
    await qa.start()
    assert await _until(lambda: qa.active_count == 0 and qa.queue_depth == 0)
    assert calls == []  # never started, so never invoked
    assert (await store.get("S")).state is RunState.QUEUED  # not left RUNNING for orphan recovery
    qa._lease_task.cancel()
    await qa.stop()
    qb = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    await qb.start()
    assert await _until(lambda: calls)
    assert calls == [("S", False)]  # a normal queued run: not resumed, so no checkpoint is required
    qb._lease_task.cancel()
    await qb.stop()


# ── follow-up 4664299715: a requeued orphan still requires a checkpoint on the next claim ──

async def test_an_orphan_requeued_but_never_executed_is_still_resumed_on_the_next_claim():
    from tests.test_orchestrator_queue_round_three import KIND as SEEDED_KIND, _seed

    async def job(resumed: bool = False) -> None:
        return None

    durable.register_job_kind(SEEDED_KIND, lambda p, rid: (job, (), {}))
    store, lease = RunStore(), RunLease()
    await _seed(store, "orphan", RunState.RUNNING, None, created_at=1.0)
    await _seed(store, "fresh", RunState.QUEUED, None, created_at=2.0)
    first = DurableLedger(store, lease, holder="first")
    claimed = {c.run_id: c for c in await first.reconcile()}
    assert claimed["orphan"].kwargs == {"resumed": True} and claimed["fresh"].kwargs == {}
    # the process dies before executing either: leases lapse, the records are QUEUED
    for run_id in claimed:
        await lease.release(run_lease_key(run_id), "first", first._tokens[run_id])
    second = DurableLedger(store, lease, holder="second")
    again = {c.run_id: c for c in await second.reconcile()}
    assert again["orphan"].kwargs == {"resumed": True}  # still needs its checkpoint
    assert again["fresh"].kwargs == {}  # a never started entry runs normally


# ── follow-up 4664299710: a queue owned run left in STARTING is recovered ──────────

async def test_a_queue_owned_run_left_in_starting_is_redispatched_as_a_fresh_run():
    from tests.test_orchestrator_queue_round_three import KIND as SEEDED_KIND, _seed

    async def job(resumed: bool = False) -> None:
        return None

    durable.register_job_kind(SEEDED_KIND, lambda p, rid: (job, (), {}))
    store, lease = RunStore(), RunLease()
    await _seed(store, "mid-start", RunState.STARTING, None, created_at=1.0)  # crashed between two writes
    ledger = DurableLedger(store, lease, holder="h")
    claimed = await ledger.reconcile()
    assert [c.run_id for c in claimed] == ["mid-start"]
    assert claimed[0].kwargs == {}  # the job never ran, so it is not a resumed orphan
    assert (await store.get("mid-start")).state is RunState.QUEUED
    kinds = [e.kind for e in await store.list_events("mid-start")]
    assert "redispatched" in kinds


# ── follow-up helpers: fakes shared by the workflow adapter follow-ups below ────

class _FakeCheckpoints:
    def __init__(self, docs) -> None:
        self.docs = docs

    async def save(self, run) -> None:
        return None

    async def restore_in_flight_runs(self):
        return self.docs


def _orchestrator(monkeypatch, docs, *, kill_switch: bool = False):
    from services import workflow_orchestrator as wfo
    monkeypatch.setattr("packages.config.autonomy_limits.kill_switch_engaged", lambda: kill_switch)
    orch = wfo.WorkflowOrchestrator()
    orch._checkpoint_store = _FakeCheckpoints(docs)
    return orch


# ── follow-up 4664299764: a refused workflow settles the durable run as failed ───

async def test_a_workflow_refused_by_the_kill_switch_settles_the_durable_run_as_failed(monkeypatch):
    from services import orchestrator_supervisor as sup
    from services.workflow_orchestrator import ExecutionRequest

    orch = _orchestrator(monkeypatch, [], kill_switch=True)
    with pytest.raises(RuntimeError):
        await sup._resume_workflow(orch, ExecutionRequest(request="do it"), "wf-refused")
    # the direct execute() contract is unchanged: it still returns the failed run
    run = await orch.execute(ExecutionRequest(request="do it"), resume_run_id="wf-direct")
    assert run.status == "failed"


# ── follow-up 4664299771: a restored run is requeued with its job descriptor ─────

async def test_a_restored_run_is_requeued_with_a_job_descriptor(monkeypatch):
    from services import orchestrator_supervisor as sup
    from services.workflow_orchestrator import ExecutionRequest

    seen: dict = {}

    class _Queue:
        async def enqueue(self, run_id, fn, *args, **kwargs):
            seen.update(kwargs)
            return True

    monkeypatch.setattr(oq, "get_orchestrator_queue", lambda: _Queue())
    orch = _orchestrator(monkeypatch, [])
    req = ExecutionRequest(request="do it", user_id="u1")
    run = type("R", (), {"_request": req})()
    await orch._requeue_restored("wf-legacy", run)
    assert seen["durable_job"] == sup.workflow_execute_job(req)
    assert seen["durable_job"] is not None


# ── follow-up 4664299781: a takeover reads the latest checkpoint ─────────────────

async def test_a_takeover_reads_the_latest_checkpoint_not_the_cached_run(monkeypatch):
    doc = {"run_id": "wf-take", "snapshot": {"status": "running", "retry_count": 2,
                                             "_request": {"request": "do it"}}}
    orch = _orchestrator(monkeypatch, [doc])
    stale = orch._run_from_snapshot("wf-take", {"status": "running", "retry_count": 0})
    orch._runs["wf-take"] = stale
    assert await orch.load_checkpointed_run("wf-take") is stale  # a local continuation keeps its state
    fresh = await orch.load_checkpointed_run("wf-take", refresh=True)
    assert fresh is not stale and fresh.retry_count == 2
    assert orch._runs["wf-take"] is fresh


# ── follow-up 4664299759: a resume uses the newer checkpoint request ─────────────

async def test_resume_prefers_the_newer_checkpoint_request_without_its_credentials():
    from services import orchestrator_supervisor as sup
    from services.workflow_orchestrator import ExecutionRequest

    executed: list = []

    class _Orch:
        async def load_checkpointed_run(self, run_id, refresh=False):
            req = ExecutionRequest(request="do it", metadata={"additional_instructions": "redirected"})
            return type("R", (), {"_request": req})()

        async def execute(self, req, resume_run_id=None):
            executed.append(req)
            return type("R", (), {"status": "done", "error": None})()

    dispatched = ExecutionRequest(request="do it", github_token=_FAKE_TOKEN)
    await sup._resume_workflow(_Orch(), dispatched, "wf-redirect", resumed=True)
    assert executed[0].metadata == {"additional_instructions": "redirected"}
    assert executed[0].github_token == _FAKE_TOKEN  # the dispatch's own credential, never a stored one


# ── follow-up 4664616521: a stale claimant must not report a retry as claimed ─────

async def test_a_claimant_whose_lease_moved_on_during_the_retry_event_is_not_admitted():
    from packages.runs.models import RunRecord

    store, lease = RunStore(), RunLease()
    await store.create(RunRecord(run_id="retry-race", workflow_id="retry-race",
                                 state=RunState.QUEUED, initiated_by="test"))
    await store.update("retry-race", {"state": RunState.FAILED})
    reached, gate = asyncio.Event(), asyncio.Event()
    real_append = store.append_event
    first = {"pending": True}

    async def pausing_append(run_id, kind, *a, **kw):
        if kind == "retry_claimed" and first["pending"]:
            first["pending"] = False
            reached.set()
            await gate.wait()
        return await real_append(run_id, kind, *a, **kw)

    store.append_event = pausing_append
    a = DurableLedger(store, lease, holder="a")
    b = DurableLedger(store, lease, holder="b")
    task = asyncio.create_task(a.record("retry-race", (KIND, {})))
    await asyncio.wait_for(reached.wait(), 5)
    # A installed its token for the retry and is paused writing the retry event; its lease
    # lapses and B takes over the now QUEUED record with a newer token.
    await lease.release(run_lease_key("retry-race"), "a", a._tokens["retry-race"])
    assert await b.record("retry-race", (KIND, {})) is RecordOutcome.CLAIMED
    gate.set()
    assert await asyncio.wait_for(task, 5) is RecordOutcome.HELD_ELSEWHERE
    assert "retry-race" not in a._tokens
    rec = await store.get("retry-race")
    assert rec.lease_token == b._tokens["retry-race"]


# ── round five, 4664661790: a takeover never runs from a stale cached run ─────────

class _RaisingCheckpoints(_FakeCheckpoints):
    async def restore_in_flight_runs(self):
        raise RuntimeError("checkpoint store down")


@pytest.mark.parametrize("store_state", ["raises", "empty"])
async def test_a_takeover_with_a_stale_cached_run_and_no_loadable_checkpoint_fails_closed(
        monkeypatch, store_state):
    from services import orchestrator_supervisor as sup
    from services.workflow_orchestrator import ExecutionRequest

    orch = _orchestrator(monkeypatch, [])
    if store_state == "raises":
        orch._checkpoint_store = _RaisingCheckpoints([])
    orch._runs["wf-stale"] = orch._run_from_snapshot("wf-stale", {"status": "running", "retry_count": 0})
    executed: list = []

    async def execute(req, resume_run_id=None):
        executed.append(resume_run_id)

    orch.execute = execute
    assert await orch.load_checkpointed_run("wf-stale", refresh=True) is None
    assert await orch.load_checkpointed_run("wf-stale") is orch._runs["wf-stale"]  # local continuation
    with pytest.raises(sup.CheckpointUnavailable):
        await sup._resume_workflow(orch, ExecutionRequest(request="do it"), "wf-stale", resumed=True)
    assert executed == []


# ── round five, 4664665024: a fresh enqueue settles a refused workflow as failed ──

@pytest.mark.parametrize("refusal", ["kill_switch", "quota"])
async def test_a_fresh_approve_async_refused_by_the_orchestrator_settles_the_durable_run_failed(
        monkeypatch, refusal):
    from services.workflow_orchestrator import ExecutionRequest

    orch = _orchestrator(monkeypatch, [], kill_switch=refusal == "kill_switch")
    if refusal == "quota":
        async def over(_user_id):
            return "daily token cap reached"
        monkeypatch.setattr("packages.ai.user_token_quota.user_quota_refusal_async", over)
    req = ExecutionRequest(request="do it", user_id="u1")
    run = orch._run_from_snapshot("wf-fresh", {"status": "awaiting_approval"})
    run._request = req
    orch._runs["wf-fresh"] = run
    store = RunStore()
    q = OrchestratorQueue(max_concurrent=2, store=store, lease=RunLease())
    monkeypatch.setattr(oq, "get_orchestrator_queue", lambda: q)
    await q.start()
    await orch.approve_async("wf-fresh")

    async def settled() -> bool:
        rec = await store.get("wf-fresh")
        return rec is not None and rec.is_terminal

    for _ in range(200):
        if await settled():
            break
        await asyncio.sleep(0.01)
    rec = await store.get("wf-fresh")
    q._lease_task.cancel()
    await q.stop()
    assert rec.state is RunState.FAILED
    assert "WorkflowRunFailed" in (rec.failure_reason or "")


# ── round five, 4664657058: renewal and self fencing never wait for reconcile or settlement ──

@pytest.mark.parametrize("stalled", ["reconcile", "settlement"])
async def test_a_stalled_reconcile_or_settlement_does_not_delay_renewal_or_self_fencing(
        monkeypatch, stalled):
    from tests.test_orchestrator_queue_round_three import _running_job_queue

    q, lease, clock = await _running_job_queue(monkeypatch)

    async def forever(*a, **kw):
        await asyncio.sleep(3600)

    if stalled == "reconcile":
        monkeypatch.setattr(q, "reconcile", forever)
    else:
        real_flush = q._ledger.flush_pending
        monkeypatch.setattr(q._ledger, "flush_pending", forever)
    real_renew, renewals = lease.renew, []

    async def counting(*a, **kw):
        renewals.append(1)
        return await real_renew(*a, **kw)

    lease.renew = counting
    for _ in range(3):  # healthy renewals while the stall is in progress
        clock["t"] += 4
        await asyncio.wait_for(q._maintain(), timeout=1.0)
    assert len(renewals) == 3, "a stalled reconcile or settlement write blocked the renewal passes"
    assert q.is_active("R")

    async def broken(*a, **kw):
        raise RuntimeError("store unreachable")

    lease.renew = broken
    for _ in range(2):  # renewals now fail: 8 s without one is past ttl 12 minus one renew interval
        clock["t"] += 4
        await asyncio.wait_for(q._maintain(), timeout=1.0)
    assert await _until(lambda: not q.is_active("R")), "the job outlived its safe lease window"
    assert remaining_s(await lease.current(run_lease_key("R"))) > 0  # cancelled before the store expiry
    if stalled == "settlement":
        monkeypatch.setattr(q._ledger, "flush_pending", real_flush)  # so stop() can flush
    await q.stop()


# ── round five, 4664681085: no admission path reports success on a lease that moved on ──

async def test_a_claimant_whose_lease_moved_on_during_the_queued_walk_is_not_admitted():
    from packages.runs.models import RunRecord

    store, lease = RunStore(), RunLease()
    await store.create(RunRecord(run_id="queued-race", workflow_id="queued-race",
                                 state=RunState.QUEUED, initiated_by=durable.ACTOR))
    reached, gate = asyncio.Event(), asyncio.Event()
    real_get, calls = store.get, {"n": 0}

    async def pausing_get(run_id):
        calls["n"] += 1
        if calls["n"] == 2:  # record() read it first; the second read is the walk to QUEUED
            reached.set()
            await gate.wait()
        return await real_get(run_id)

    store.get = pausing_get
    a = DurableLedger(store, lease, holder="a")
    b = DurableLedger(store, lease, holder="b")
    task = asyncio.create_task(a.record("queued-race", (KIND, {})))
    await asyncio.wait_for(reached.wait(), 5)
    await lease.release(run_lease_key("queued-race"), "a", a._tokens["queued-race"])
    assert await b.record("queued-race", (KIND, {})) is RecordOutcome.CLAIMED
    gate.set()
    assert await asyncio.wait_for(task, 5) is RecordOutcome.HELD_ELSEWHERE
    assert "queued-race" not in a._tokens
    assert (await store.get("queued-race")).lease_token == b._tokens["queued-race"]


async def test_a_claim_whose_lease_moved_on_during_the_redispatch_event_is_not_returned():
    from tests.test_orchestrator_queue_round_three import KIND as SEEDED_KIND, _seed

    async def job(resumed: bool = False) -> None:
        return None

    durable.register_job_kind(SEEDED_KIND, lambda p, rid: (job, (), {}))
    store, lease = RunStore(), RunLease()
    await _seed(store, "claim-race", RunState.QUEUED, None, created_at=1.0)
    reached, gate = asyncio.Event(), asyncio.Event()
    real_append, first = store.append_event, {"pending": True}

    async def pausing_append(run_id, kind, *a, **kw):
        if kind == "redispatched" and first["pending"]:
            first["pending"] = False
            reached.set()
            await gate.wait()
        return await real_append(run_id, kind, *a, **kw)

    store.append_event = pausing_append
    a = DurableLedger(store, lease, holder="a")
    b = DurableLedger(store, lease, holder="b")
    task = asyncio.create_task(a.reconcile())
    await asyncio.wait_for(reached.wait(), 5)
    await lease.release(run_lease_key("claim-race"), "a", a._tokens["claim-race"])
    assert [c.run_id for c in await b.reconcile()] == ["claim-race"]
    gate.set()
    assert await asyncio.wait_for(task, 5) == []  # A must not run what B now owns
    assert "claim-race" not in a._tokens
    assert (await store.get("claim-race")).lease_token == b._tokens["claim-race"]


# ── round five, 4664645540: a start whose event and rollback both failed is still a fresh run ──

async def _failed_start_queue(monkeypatch):
    """A queue whose first start commits RUNNING, then loses the event, the read and the rollback."""
    monkeypatch.setattr(oq.runs_settings, "lease_renew_s", lambda: 0.2)
    store, lease = RunStore(), RunLease()
    calls: list[tuple[str, bool]] = []

    async def job(run_id: str, resumed: bool = False) -> None:
        calls.append((run_id, resumed))

    durable.register_job_kind(KIND, lambda p, rid: (job, (rid,), {}))
    real_append, real_get, real_update = store.append_event, store.get, store.update
    outage = {"down": False, "fired": False}

    async def append(run_id, kind, data=None, actor=None):
        if kind == "state_changed" and (data or {}).get("to") == "running" and not outage["fired"]:
            outage["fired"] = outage["down"] = True  # the store drops right after RUNNING committed
            raise RuntimeError("event store down")
        return await real_append(run_id, kind, data, actor)

    async def get(run_id):
        if outage["down"]:
            raise RuntimeError("store down")
        return await real_get(run_id)

    async def update(run_id, fields, **kw):
        if outage["down"]:
            raise RuntimeError("store down")
        return await real_update(run_id, fields, **kw)

    store.append_event, store.get, store.update = append, get, update
    q = OrchestratorQueue(max_concurrent=2, store=store, lease=lease)
    assert await q.enqueue("S", job, "S", durable_job=(KIND, {})) is True
    await q.start()
    assert await _until(lambda: outage["fired"] and q.active_count == 0)
    return q, store, lease, calls, outage, real_get


async def test_a_failed_start_event_and_failed_rollback_is_retried_until_the_run_is_fresh_again(monkeypatch):
    q, store, lease, calls, outage, real_get = await _failed_start_queue(monkeypatch)
    assert calls == []  # never invoked
    assert "S" in q._ledger.pending_ids() and "S" in q._ledger._tokens  # the lease is kept, the rollback pending
    assert (await real_get("S")).state is RunState.RUNNING
    outage["down"] = False  # the store recovers: the lease loop retries the rollback, then re-dispatches
    assert await _until(lambda: calls), "the never started run was not dispatched again"
    assert calls == [("S", False)]  # a fresh queued run: not resumed, not failed with CheckpointUnavailable
    assert await _until(lambda: q.active_count == 0)
    rec = await real_get("S")
    assert rec.state is RunState.SUCCEEDED and rec.attempt == 1
    await q.stop()


async def test_a_run_left_running_by_an_unconfirmed_start_is_not_resumed_by_another_process(monkeypatch):
    q, store, lease, calls, outage, real_get = await _failed_start_queue(monkeypatch)
    q._lease_task.cancel()  # the process dies with the rollback still pending
    await lease.release(run_lease_key("S"), q._ledger.holder, q._ledger._tokens["S"])
    outage["down"] = False
    assert (await real_get("S")).state is RunState.RUNNING
    other = DurableLedger(store, lease, holder="other")
    claimed = await other.reconcile()
    assert [c.run_id for c in claimed] == ["S"]
    assert claimed[0].kwargs == {}  # no start evidence: a fresh run, so no checkpoint is required
    rec = await real_get("S")
    assert rec.attempt == 1 and not (rec.dispatch or {}).get("resumed")


async def test_stop_keeps_the_lease_of_a_start_whose_rollback_is_still_pending(monkeypatch):
    q, store, lease, calls, outage, real_get = await _failed_start_queue(monkeypatch)
    holder = q._ledger.holder
    await q.stop()  # the store is still down
    assert (await lease.current(run_lease_key("S")))["holder"] == holder
    assert "S" in q._ledger.pending_ids() and calls == []
    outage["down"] = False
    assert await _until(lambda: (q._ledger is not None and "S" not in q._ledger.pending_ids()))
    q._lease_task.cancel()


# ── round five verifier: a reconcile longer than one renew interval still finishes ──

async def test_a_reconcile_slower_than_one_renew_interval_is_not_cancelled(monkeypatch):
    monkeypatch.setattr(oq.runs_settings, "lease_renew_s", lambda: 0.05)
    q = OrchestratorQueue(max_concurrent=1, store=RunStore(), lease=RunLease())
    q._running = True
    finished = asyncio.Event()

    async def slow_reconcile(*a, **kw):
        await asyncio.sleep(0.2)  # four renew intervals: a large backlog
        finished.set()

    monkeypatch.setattr(q, "reconcile", slow_reconcile)
    await q._maintain()
    for _ in range(5):  # later passes must neither cancel it nor start a second one
        await asyncio.sleep(0.05)
        await q._maintain()
    assert await _until(finished.is_set, 2.0), "a slow reconcile was cancelled, so its claims were thrown away"
    q._running = False


async def test_a_hung_housekeeping_pass_is_abandoned_so_later_passes_run_again(monkeypatch):
    monkeypatch.setattr(oq.runs_settings, "lease_renew_s", lambda: 0.01)
    monkeypatch.setattr(oq, "_HOUSEKEEP_INTERVALS", 5)
    q = OrchestratorQueue(max_concurrent=1, store=RunStore(), lease=RunLease())
    q._running = True
    calls = []

    async def reconcile(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            await asyncio.sleep(3600)  # a store call that never returns

    monkeypatch.setattr(q, "reconcile", reconcile)
    await q._maintain()
    for _ in range(20):
        await asyncio.sleep(0.01)
        await q._maintain()
    assert await _until(lambda: len(calls) >= 2, 2.0), "one hung reconcile stopped recovery for good"
    q._running = False
    if q._housekeeping is not None:
        q._housekeeping.cancel()
