"""Verifier fixes for runtime cancel: process-group kill, real adapter artifacts, no symlink reads."""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import pytest

from runtimes.adapters.aider import AiderAdapter
from runtimes.adapters.goose import GooseAdapter
from runtimes.artifact_collection import _read_text
from runtimes.base import RuntimeAdapter, RuntimeCapability, RuntimeHealth, TaskResult, TaskSpec


class TreeAdapter(RuntimeAdapter):
    """Parent ignores SIGTERM and leaves a sleeping grandchild."""

    RUNTIME_ID = "fake_tree"
    CAPABILITIES = frozenset(RuntimeCapability)
    CANCEL_GRACE_SEC = 0.5
    proc: Any = None
    gpid = 0

    async def health_check(self) -> RuntimeHealth:
        return RuntimeHealth(runtime_id=self.RUNTIME_ID, available=True)

    async def execute(self, spec: TaskSpec) -> TaskResult:
        self.proc = await asyncio.create_subprocess_exec(
            "sh", "-c", 'trap "" TERM; sleep 30 & echo $!; wait',
            stdout=asyncio.subprocess.PIPE, start_new_session=True)
        self.track_process(spec.task_id, self.proc)
        self.gpid = int((await self.proc.stdout.readline()).strip())
        await self.proc.wait()
        return TaskResult(self.RUNTIME_ID, spec.task_id, True, "x")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie counts as gone
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def test_cancel_kills_grandchildren_of_the_process():
    async def go():
        a = TreeAdapter()
        job = asyncio.ensure_future(a.execute(TaskSpec(task_id="g", instruction="x", timeout_sec=60)))
        for _ in range(200):
            if a.gpid:
                break
            await asyncio.sleep(0.02)
        assert a.gpid and _alive(a.gpid)
        try:
            assert await a.cancel("g") is True
            with pytest.raises(asyncio.CancelledError):
                await job
            await asyncio.sleep(0.2)
            assert not _alive(a.gpid)
        finally:
            if _alive(a.gpid):
                os.kill(a.gpid, 9)
    asyncio.run(go())


def _fake_cli(tmp_path, body: str) -> str:
    path = tmp_path / "fakecli"
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return str(path)


@pytest.mark.parametrize("cls", [AiderAdapter, GooseAdapter])
def test_real_adapter_lists_only_files_written_during_the_run(cls, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "old.txt").write_text("already here")
    past = time.time() - 3600
    os.utime(ws / "old.txt", (past, past))
    (ws / ".git").mkdir()
    (ws / ".git" / "cfg").write_text("x")
    cli = _fake_cli(tmp_path, "echo produced > made.txt")

    async def go():
        adapter = cls({"bin": cli})
        result = await adapter.execute(TaskSpec(task_id="r1", instruction="x",
                                                workspace_path=str(ws), timeout_sec=30))
        assert result.success is True
        return [a.name for a in await adapter.list_artifacts("r1")]

    assert asyncio.run(go()) == ["made.txt"]


def test_artifact_scan_skips_oversized_files(tmp_path, monkeypatch):
    from runtimes import tracking
    monkeypatch.setattr(tracking, "MAX_ARTIFACT_FILE_BYTES", 10)
    (tmp_path / "small").write_text("ok")
    (tmp_path / "big").write_text("x" * 50)
    assert [a.name for a in tracking._scan(tmp_path)] == ["small"]


def test_read_text_refuses_a_symlink(tmp_path):
    target = tmp_path / "secret.txt"
    target.write_text("top secret")
    link = tmp_path / "swapped.txt"
    link.symlink_to(target)
    with pytest.raises(OSError):
        _read_text(str(link), 1000)
    assert _read_text(str(target), 1000) == "top secret"
