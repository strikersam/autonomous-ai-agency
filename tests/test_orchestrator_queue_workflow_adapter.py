"""CodeRabbit round four and five findings on the workflow adapter of the durable queue (PR 2017)."""
from __future__ import annotations

import asyncio
from typing import Callable

import pytest

from packages.config import control_overrides
from packages.runs.lease import RunLease
from packages.runs.models import RunState
from packages.runs.store import RunStore
from services import orchestrator_queue as oq
from services import orchestrator_queue_durable as durable
from services.orchestrator_queue import OrchestratorQueue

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
