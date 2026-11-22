"""Runtime adapters: default cancel / status / list_artifacts, cancel wiring, artifact collection."""
from __future__ import annotations

import asyncio
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest

from packages.runs import task_binding
from packages.runs.artifacts import ArtifactStore
from packages.runs.models import RunRecord
from packages.runs.store import RunStore
from runtimes.base import (
    RuntimeAdapter, RuntimeCapability, RuntimeHealth, TaskResult, TaskSpec,
)
from runtimes.manager import RuntimeManager
from runtimes.routing import RoutingPolicy

SECRET = "sk-" + "a1B2c3D4e5" * 4
IGNORE_TERM = "import signal,time;signal.signal(signal.SIGTERM, signal.SIG_IGN);time.sleep(30)"


class SleepAdapter(RuntimeAdapter):
    """Subprocess adapter: runs a long command and registers the process handle."""

    RUNTIME_ID = "fake_sleep"
    CAPABILITIES = frozenset(RuntimeCapability)
    OUTPUT_SUBDIR = "out"
    CANCEL_GRACE_SEC = 0.5
    argv: tuple[str, ...] = ("sleep", "30")
    proc: Any = None

    async def health_check(self) -> RuntimeHealth:
        return RuntimeHealth(runtime_id=self.RUNTIME_ID, available=True)

    async def execute(self, spec: TaskSpec) -> TaskResult:
        self.proc = await asyncio.create_subprocess_exec(*self.argv)
        self.track_process(spec.task_id, self.proc)
        await self.proc.wait()
        return TaskResult(self.RUNTIME_ID, spec.task_id, True, "done")


class QuickAdapter(SleepAdapter):
    RUNTIME_ID = "fake_quick"

    async def execute(self, spec: TaskSpec) -> TaskResult:
        return TaskResult(self.RUNTIME_ID, spec.task_id, True, "ok")


def _spec(task_id: str = "t1", workspace: str | None = None) -> TaskSpec:
    return TaskSpec(task_id=task_id, instruction="x", workspace_path=workspace, timeout_sec=60)


async def _running(adapter: SleepAdapter, spec: TaskSpec) -> asyncio.Task[Any]:
    job = asyncio.ensure_future(adapter.execute(spec))
    for _ in range(100):
        if adapter.proc is not None:
            break
        await asyncio.sleep(0.02)
    assert adapter.proc is not None
    return job


def test_cancel_terminates_subprocess_and_status_is_cancelled():
    async def go():
        adapter = SleepAdapter()
        job = await _running(adapter, _spec())
        assert (await adapter.status("t1")).state == "running"
        t0 = time.monotonic()
        assert await adapter.cancel("t1") is True
        assert time.monotonic() - t0 < adapter.CANCEL_GRACE_SEC + 1
        with pytest.raises(asyncio.CancelledError):
            await job
        assert adapter.proc.returncode is not None
        st = await adapter.status("t1")
        assert st.state == "cancelled" and st.started_at is not None
    asyncio.run(go())


def test_cancel_kills_a_process_that_ignores_sigterm_after_grace():
    async def go():
        adapter = SleepAdapter()
        adapter.argv = (sys.executable, "-c", IGNORE_TERM)
        job = await _running(adapter, _spec())
        await asyncio.sleep(0.3)  # let the child install its SIGTERM handler
        t0 = time.monotonic()
        assert await adapter.cancel("t1") is True
        assert time.monotonic() - t0 < 4
        assert adapter.proc.returncode == -9  # SIGKILL
        with pytest.raises(asyncio.CancelledError):
            await job
    asyncio.run(go())


def test_status_unknown_and_cancel_of_unknown_task():
    async def go():
        adapter = SleepAdapter()
        assert (await adapter.status("nope")).state == "unknown"
        assert await adapter.cancel("nope") is False
        assert await adapter.list_artifacts("nope") == []
    asyncio.run(go())


def test_finished_task_reports_finished():
    async def go():
        adapter = QuickAdapter()
        await adapter.execute(_spec("q"))
        assert (await adapter.status("q")).state == "finished"
        assert await adapter.cancel("q") is False
    asyncio.run(go())


def test_list_artifacts_reads_only_the_declared_output_dir(tmp_path):
    async def go():
        out = tmp_path / "out"
        out.mkdir()
        (out / "report.md").write_text("hello")
        (tmp_path / "other.txt").write_text("not an output")
        adapter = QuickAdapter()
        await adapter.execute(_spec("q", str(tmp_path)))
        arts = await adapter.list_artifacts("q")
        assert [(a.name, a.size) for a in arts] == [("report.md", 5)]
        undeclared = QuickAdapter()
        undeclared.OUTPUT_SUBDIR = None
        await undeclared.execute(_spec("q", str(tmp_path)))
        assert await undeclared.list_artifacts("q") == []
    asyncio.run(go())


def _manager(adapter: SleepAdapter, monkeypatch) -> RuntimeManager:
    mgr = RuntimeManager(policy=RoutingPolicy(preferred_runtime_id=adapter.RUNTIME_ID,
                                              fallback_runtime_ids=[]))
    mgr.register(adapter)
    monkeypatch.setattr(mgr._health, "is_available", lambda _rid: True)
    return mgr


def _binding(store: RunStore | None, run_id: str | None) -> Any:
    return SimpleNamespace(
        task_id="t1", cancel=asyncio.Event(), heartbeat=SimpleNamespace(lost=asyncio.Event()),
        store=store, run_id=run_id, recording=store is not None)


def test_cancelled_bound_run_stops_its_runtime(monkeypatch):
    async def go():
        adapter = SleepAdapter()
        mgr = _manager(adapter, monkeypatch)
        binding = _binding(None, None)
        token = task_binding.current_run.set(binding)
        try:
            asyncio.get_running_loop().call_later(0.5, binding.cancel.set)
            with pytest.raises(task_binding.RunCancelled):
                await task_binding.guard(binding, mgr.execute(_spec()))
        finally:
            task_binding.current_run.reset(token)
        assert adapter.proc.returncode is not None
        assert (await adapter.status("t1")).state == "cancelled"
    asyncio.run(go())


async def _bound_run() -> tuple[RunStore, str, Any]:
    runs = RunStore(None)
    run = await runs.create(RunRecord(owner_id="alice", company_id="acme"))
    return runs, run.run_id, _binding(runs, run.run_id)


def test_artifacts_are_stored_redacted_and_binary_as_reference(tmp_path, monkeypatch):
    async def go():
        out = tmp_path / "out"
        out.mkdir()
        (out / "notes.txt").write_text(f"token {SECRET} end")
        (out / "blob.bin").write_bytes(b"\x00\xff\xfe\x01")
        adapter = QuickAdapter()
        mgr = _manager(adapter, monkeypatch)
        runs, run_id, binding = await _bound_run()
        token = task_binding.current_run.set(binding)
        try:
            await mgr.execute(_spec("t1", str(tmp_path)))
        finally:
            task_binding.current_run.reset(token)
        store = ArtifactStore(runs)
        refs = {r.name: r for r in await store.list(run_id)}
        assert set(refs) == {"notes.txt", "blob.bin"}
        text = await store.get(run_id, refs["notes.txt"].artifact_id)
        assert SECRET not in text.content and refs["notes.txt"].redacted is True
        blob = await store.get(run_id, refs["blob.bin"].artifact_id)
        assert blob.content.startswith("file://") and refs["blob.bin"].extra["reference"] is True
    asyncio.run(go())


def test_artifact_collection_failure_does_not_fail_the_task(tmp_path, monkeypatch, caplog):
    async def go():
        out = tmp_path / "out"
        out.mkdir()
        (out / "a.txt").write_text("x")
        adapter = QuickAdapter()
        mgr = _manager(adapter, monkeypatch)
        _runs, _rid, binding = await _bound_run()

        async def boom(*_a: Any, **_k: Any) -> None:
            raise RuntimeError("store down")

        monkeypatch.setattr(ArtifactStore, "put", boom)
        token = task_binding.current_run.set(binding)
        try:
            result, _decision = await mgr.execute(_spec("t1", str(tmp_path)))
        finally:
            task_binding.current_run.reset(token)
        assert result.success is True
    with caplog.at_level("WARNING", logger="qwen-proxy"):
        asyncio.run(go())
    assert "not stored" in caplog.text


async def test_a_spec_without_tracking_fields_still_executes():
    """Tracking is best effort: a minimal spec (no workspace_path) must run, not crash."""
    import types

    from runtimes.base import RuntimeAdapter

    class _Minimal(RuntimeAdapter):
        RUNTIME_ID = "minimal_probe"

        async def execute(self, spec):
            return types.SimpleNamespace(success=True, output="ran")

        async def health_check(self):
            return None

    adapter = object.__new__(_Minimal)
    result = await _Minimal.execute(adapter, types.SimpleNamespace(task_id="t1"))
    assert result.output == "ran"
