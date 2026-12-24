"""tests/test_internal_agent_cancel_cleanup.py — sandbox closed when a run is cancelled.

The task coordinator's execution timeout ("Execution timed out after 600s")
cancels ``InternalAgentAdapter.execute``. Cancellation is not an ``Exception``,
so the old cleanup branch never ran: the sandbox stayed open and its SDK client
(aiohttp, for Daytona) surfaced later as "Unclosed client session" errors.
"""
from __future__ import annotations

import asyncio
import tempfile

import pytest

from runtimes.adapters import internal_agent
from runtimes.base import RuntimeExecutionError, TaskSpec


class _FakeSession:
    def __init__(self) -> None:
        self.closed = False

    async def seed_from_worktree(self, path: str) -> bool:
        return True

    async def close(self) -> None:
        self.closed = True


def _attach(session: _FakeSession):
    async def _maybe_attach(runner, spec, required=False):  # noqa: ANN001
        return session

    return _maybe_attach


async def test_cancelled_run_closes_sandbox(monkeypatch):
    session = _FakeSession()
    started = asyncio.Event()

    async def _hang(self, *args, **kwargs):  # noqa: ANN001
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(internal_agent.AgentRunner, "run", _hang)
    monkeypatch.setattr("services.e2b_sandbox.maybe_attach_e2b", _attach(session))
    with tempfile.TemporaryDirectory() as tmp:
        adapter = internal_agent.InternalAgentAdapter({"workspace_root": tmp})
        task = asyncio.create_task(
            adapter.execute(TaskSpec(task_id="t-cancel", instruction="x", workspace_path=tmp))
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert session.closed is True


async def test_failed_run_still_closes_sandbox(monkeypatch):
    session = _FakeSession()

    async def _boom(self, *args, **kwargs):  # noqa: ANN001
        raise RuntimeError("llm exploded")

    monkeypatch.setattr(internal_agent.AgentRunner, "run", _boom)
    monkeypatch.setattr("services.e2b_sandbox.maybe_attach_e2b", _attach(session))
    with tempfile.TemporaryDirectory() as tmp:
        adapter = internal_agent.InternalAgentAdapter({"workspace_root": tmp})
        with pytest.raises(RuntimeExecutionError):
            await adapter.execute(TaskSpec(task_id="t-fail", instruction="x", workspace_path=tmp))
    assert session.closed is True


async def _hang_forever(*args, **kwargs):  # noqa: ANN001, ANN002, ANN003
    await asyncio.sleep(3600)


async def test_cancel_while_seeding_closes_sandbox(monkeypatch):
    """Cancellation can land before the run starts, while the sandbox is seeded."""
    session = _FakeSession()
    started = asyncio.Event()

    async def _slow_seed(path: str) -> bool:
        started.set()
        await asyncio.sleep(3600)
        return True

    session.seed_from_worktree = _slow_seed  # type: ignore[method-assign]
    monkeypatch.setattr("services.e2b_sandbox.maybe_attach_e2b", _attach(session))
    with tempfile.TemporaryDirectory() as tmp:
        adapter = internal_agent.InternalAgentAdapter({"workspace_root": tmp})
        task = asyncio.create_task(
            adapter.execute(TaskSpec(task_id="t-seed", instruction="x", workspace_path=tmp))
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert session.closed is True


async def test_cancel_while_extracting_closes_sandbox(monkeypatch):
    """...or after it, while the sandbox's edits are copied back."""
    session = _FakeSession()
    started = asyncio.Event()

    async def _done(self, *args, **kwargs):  # noqa: ANN001
        return {"steps": [], "summary": "ok"}

    async def _slow_extract(path: str) -> list[str]:
        started.set()
        await asyncio.sleep(3600)
        return []

    session.extract_changes_to_worktree = _slow_extract  # type: ignore[attr-defined]
    monkeypatch.setattr(internal_agent.AgentRunner, "run", _done)
    monkeypatch.setattr("services.e2b_sandbox.maybe_attach_e2b", _attach(session))
    with tempfile.TemporaryDirectory() as tmp:
        adapter = internal_agent.InternalAgentAdapter({"workspace_root": tmp})
        task = asyncio.create_task(
            adapter.execute(TaskSpec(task_id="t-extract", instruction="x", workspace_path=tmp))
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert session.closed is True


async def test_cancel_during_close_still_finishes_the_kill(monkeypatch):
    """E2B's close() marks itself closed before awaiting kill(); a cancel landing
    inside kill() must not abandon it, since a retried close() would no-op."""
    session = _FakeSession()
    in_kill, release = asyncio.Event(), asyncio.Event()
    killed: list[bool] = []

    async def _close() -> None:
        if session.closed:
            return
        session.closed = True
        in_kill.set()
        await release.wait()
        killed.append(True)

    async def _done(self, *args, **kwargs):  # noqa: ANN001
        return {"steps": [], "summary": "ok"}

    async def _no_changes(path: str) -> list[str]:
        return []

    session.close = _close  # type: ignore[method-assign]
    session.extract_changes_to_worktree = _no_changes  # type: ignore[attr-defined]
    monkeypatch.setattr(internal_agent.AgentRunner, "run", _done)
    monkeypatch.setattr("services.e2b_sandbox.maybe_attach_e2b", _attach(session))
    with tempfile.TemporaryDirectory() as tmp:
        adapter = internal_agent.InternalAgentAdapter({"workspace_root": tmp})
        task = asyncio.create_task(
            adapter.execute(TaskSpec(task_id="t-close", instruction="x", workspace_path=tmp))
        )
        await in_kill.wait()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()  # cancellation may be requested twice (runtimes/tracking.py)
        await asyncio.sleep(0.05)
        assert not task.done()  # still waiting on the kill, not abandoning it
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert killed == [True]


async def test_second_cancel_waits_for_failed_run_cleanup(monkeypatch):
    """A second cancel during ``_cleanup_failed_run`` must not let ``execute``
    return (and the run be recorded cancelled) before the sandbox is closed."""
    session = _FakeSession()
    started, in_close, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def _hang(self, *args, **kwargs):  # noqa: ANN001
        started.set()
        await asyncio.sleep(3600)

    async def _slow_close() -> None:
        in_close.set()
        await release.wait()
        session.closed = True

    session.close = _slow_close  # type: ignore[method-assign]
    monkeypatch.setattr(internal_agent.AgentRunner, "run", _hang)
    monkeypatch.setattr("services.e2b_sandbox.maybe_attach_e2b", _attach(session))
    with tempfile.TemporaryDirectory() as tmp:
        adapter = internal_agent.InternalAgentAdapter({"workspace_root": tmp})
        task = asyncio.create_task(
            adapter.execute(TaskSpec(task_id="t-cancel2", instruction="x", workspace_path=tmp))
        )
        await started.wait()
        task.cancel()
        await in_close.wait()
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()  # still waiting on cleanup after the second cancel
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert session.closed is True


async def test_cleanup_survives_a_failing_harness_persist(monkeypatch):
    """A malformed harness entry must not leak the worktree and sandbox."""
    session = _FakeSession()
    removed: list[str] = []

    def _bad_persist(*args, **kwargs):  # noqa: ANN002, ANN003
        raise ValueError("Exceeds the limit for integer string conversion")

    monkeypatch.setattr(internal_agent, "persist_spec", _bad_persist)
    monkeypatch.setattr(
        internal_agent.InternalAgentAdapter, "_remove_worktree",
        staticmethod(lambda workspace, path, tmp: removed.append(path)),
    )
    adapter = internal_agent.InternalAgentAdapter({})
    await adapter._cleanup_failed_run(True, "/wt", "/base", None, None, session)
    assert removed == ["/wt"]
    assert session.closed is True
