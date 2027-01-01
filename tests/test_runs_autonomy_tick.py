"""Phase 2 B: /api/autonomy/tick binds its execution to a durable run like the coordinator."""
from __future__ import annotations

import pytest
from starlette.requests import Request

from packages.runs import task_binding
from packages.runs.models import RunState
from tasks.models import Task
from tests._runs_task_fixtures import FakeRuntime, ok_result, queued_task, reset_process_state, sqlite_pair

_SECRET = "dummy-cron-secret"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    reset_process_state(monkeypatch)
    monkeypatch.setenv("RUNS_LEDGER_ENABLED", "true")
    monkeypatch.setenv("CRON_SECRET", _SECRET)
    monkeypatch.setenv("SELF_BOOTSTRAP_ENABLED", "true")
    monkeypatch.delenv("AGENCY_KILL_SWITCH", raising=False)


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/api/autonomy/tick",
                    "headers": [(b"x-cron-secret", _SECRET.encode())], "query_string": b""})


def _patch_runtime(monkeypatch, body) -> FakeRuntime:
    runtime = FakeRuntime(body)
    monkeypatch.setattr("tasks.service.get_runtime_manager", lambda: runtime)
    monkeypatch.setattr("tasks.heartbeat._current", None)
    return runtime


@pytest.mark.anyio
async def test_the_tick_records_a_run_and_releases_its_lease(tmp_path, monkeypatch):
    import backend.server as server
    from runtimes.base import TaskResult

    seen = {}

    async def execute(spec):
        seen["binding"] = task_binding.current_run.get()
        return TaskResult(runtime_id="internal", task_id=spec.task_id, success=False,
                          output="nope"), ok_result(spec.task_id)[1]

    _patch_runtime(monkeypatch, execute)
    async with sqlite_pair(tmp_path) as (web, other):
        task = await queued_task(web)
        monkeypatch.setattr("tasks.store.get_task_store", lambda: web)
        body = await server.autonomy_tick(_request())
        assert body["dispatch"]["task_id"] == task.task_id and body["dispatch"]["ran"] is True

        binding = seen["binding"]
        assert binding is not None and binding.recording  # the coordinator's binding
        assert task_binding.active_bindings() == []
        stored = await other.get(task.task_id)
        assert stored.current_run_id == binding.run_id
        run = await task_binding.run_store_for(other).get(binding.run_id)
        assert run.task_id == task.task_id and run.state is RunState.FAILED
        lease = await other._run_lease().current(task.task_id)
        assert lease["holder"] == ""


@pytest.mark.anyio
async def test_a_tick_that_lost_its_lease_drops_its_result(tmp_path, monkeypatch):
    import backend.server as server
    from runtimes.base import TaskResult

    async def execute(spec):
        binding = task_binding.current_run.get()
        binding.heartbeat.lost.set()  # a newer holder took the lease meanwhile
        return TaskResult(runtime_id="internal", task_id=spec.task_id, success=False,
                          output="late"), ok_result(spec.task_id)[1]

    _patch_runtime(monkeypatch, execute)
    async with sqlite_pair(tmp_path) as (web, other):
        task = await queued_task(web)
        monkeypatch.setattr("tasks.store.get_task_store", lambda: web)
        await server.autonomy_tick(_request())
        stored = await other.get(task.task_id)
        assert getattr(stored.status, "value", stored.status) == "in_progress"  # not overwritten


@pytest.mark.anyio
@pytest.mark.parametrize("heartbeat", ["tick", "status"])
async def test_a_heartbeat_does_not_run_a_purchase_nobody_approved(tmp_path, monkeypatch, heartbeat):
    import backend.server as server

    async def no_company(*_a, **_k):
        raise RuntimeError("no agency in this test")

    runtime = _patch_runtime(monkeypatch, None)
    monkeypatch.setattr("agent.agency.Agency.run_cycle", no_company)
    monkeypatch.setattr("agent.agency.Agency.start", lambda self: None)
    async with sqlite_pair(tmp_path) as (web, _):
        bought = await web.create(Task(owner_id="o@x.com", title="Buy a domain", pending_agent_run=True))
        monkeypatch.setattr("tasks.store.get_task_store", lambda: web)
        if heartbeat == "tick":
            dispatch = (await server.autonomy_tick(_request()))["dispatch"]
        else:
            await server._autonomy_bg_cycle()
            dispatch = server._autonomy_dispatch_cache
        stored = await web.get(bought.task_id)
    assert runtime.calls == 0 and dispatch["skipped"] == "waits for approval"
    assert stored.requires_approval and not stored.pending_agent_run


@pytest.mark.anyio
async def test_a_long_run_goes_on_after_the_answer_and_no_second_one_starts(tmp_path, monkeypatch):
    import asyncio

    from tasks import heartbeat

    go_on = asyncio.Event()

    async def execute(spec):
        await go_on.wait()
        return ok_result(spec.task_id)

    runtime = _patch_runtime(monkeypatch, execute)
    async with sqlite_pair(tmp_path) as (web, _):
        await queued_task(web)
        await queued_task(web, "Another bugfix")
        args = {"workspace_root": ".", "wait_s": 1.0, "intake_timeout_s": 1}
        first = await heartbeat.run_next_task(web, **args)
        second = await heartbeat.run_next_task(web, **args)
        assert first["result_status"] == "running" and "still running" in second["skipped"]
        go_on.set()
        ended = await heartbeat._current
    assert runtime.calls == 1 and ended.result == "done"


@pytest.mark.anyio
async def test_the_defects_an_independent_check_found_survive_a_heartbeat(tmp_path, monkeypatch):
    from tasks import heartbeat

    async def execute(spec):
        result, decision = ok_result(spec.task_id)
        result.metadata = {"raw_result": {"steps": [{"status": "applied", "changed_files": ["a.py"]}], "judge": {
            "verdict": "REJECTED", "notes": "The total is still wrong"}}}
        return result, decision

    _patch_runtime(monkeypatch, execute)
    async with sqlite_pair(tmp_path) as (web, _):
        task = await queued_task(web)
        await heartbeat.run_next_task(web, workspace_root=".", wait_s=20.0, intake_timeout_s=1)
        stored = await web.get(task.task_id)
    assert stored.verification.verdict == "FAIL" and stored.pending_agent_run
    assert "The total is still wrong" in stored.comments[-1].body


@pytest.mark.anyio
async def test_the_kill_switch_stops_a_heartbeat(tmp_path, monkeypatch):
    from tasks import heartbeat

    monkeypatch.setenv("AGENCY_KILL_SWITCH", "true")
    runtime = _patch_runtime(monkeypatch, None)
    async with sqlite_pair(tmp_path) as (web, _):
        await queued_task(web)
        answer = await heartbeat.run_next_task(web, workspace_root=".", wait_s=5.0, intake_timeout_s=1)
    assert answer["skipped"] == "kill switch engaged" and runtime.calls == 0
