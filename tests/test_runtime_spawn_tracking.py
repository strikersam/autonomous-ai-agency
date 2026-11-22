"""Every adapter subprocess goes through spawn_process so cancel can kill its group."""
from __future__ import annotations

import ast
import asyncio
import os
import pathlib

import pytest

from runtimes.adapters.prime_agent import PrimeAgentAdapter
from runtimes.adapters.task_harness import TaskHarnessAdapter
from runtimes.base import TaskSpec

ADAPTERS = pathlib.Path(__file__).resolve().parent.parent / "runtimes" / "adapters"
RAW_SPAWNS = {"create_subprocess_exec", "create_subprocess_shell", "Popen"}
# (file, reason) pairs that may spawn without spawn_process. Empty: none is exempt.
ALLOWLIST: dict[str, str] = {}


def test_no_raw_subprocess_spawn_in_adapters():
    offenders = []
    for path in sorted(ADAPTERS.glob("*.py")):
        if path.name in ALLOWLIST:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
                if name in RAW_SPAWNS:
                    offenders.append(f"{path.name}:{node.lineno} {name}")
    assert offenders == []


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (ProcessLookupError, OSError):
        return False


def _shim(tmp_path, pidfile) -> str:
    """CLI that ignores SIGTERM, emits one NDJSON delta, and leaves a sleeping grandchild."""
    path = tmp_path / "shimcli"
    path.write_text(
        "#!/bin/sh\n"
        '[ "$1" = "--help" ] && exit 0\n'
        '[ "$1" = "--version" ] && echo 1.0 && exit 0\n'
        'trap "" TERM\n'
        f"sleep 60 &\necho $! > {pidfile}\n"
        'echo \'{"type":"text_delta","text":"hi"}\'\n'
        'echo \'{"type":"message_update","assistantMessageEvent":{"delta":"hi"}}\'\n'
        "wait\n"
    )
    path.chmod(0o755)
    return str(path)


async def _grandchild_pid(pidfile) -> int:
    for _ in range(300):
        if pidfile.exists() and pidfile.read_text().strip():
            return int(pidfile.read_text())
        await asyncio.sleep(0.02)
    raise AssertionError("shim never started")


async def _assert_gone(pid: int) -> None:
    for _ in range(200):
        if not _alive(pid):
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"grandchild {pid} survived cancel")


def _make(cls, tmp_path, monkeypatch):
    monkeypatch.setenv("PRIME_AGENT_TRUST_WORKSPACE", "true")
    pidfile = tmp_path / "gpid"
    adapter = cls({"bin": _shim(tmp_path, pidfile), "provider": "x"})
    adapter.CANCEL_GRACE_SEC = 0.3
    return adapter, pidfile


def _spec(tmp_path, tid):
    return TaskSpec(task_id=tid, instruction="x", workspace_path=str(tmp_path), timeout_sec=60)


@pytest.mark.parametrize("cls", [TaskHarnessAdapter, PrimeAgentAdapter])
def test_cancel_during_stream_kills_group_and_ends_cleanly(cls, tmp_path, monkeypatch):
    adapter, pidfile = _make(cls, tmp_path, monkeypatch)

    async def go():
        chunks: list[str] = []

        async def consume():
            async for c in adapter.stream_execute(_spec(tmp_path, "s1")):
                chunks.append(c)

        job = asyncio.ensure_future(consume())
        gpid = await _grandchild_pid(pidfile)
        for _ in range(200):
            if chunks:
                break
            await asyncio.sleep(0.02)
        assert chunks and _alive(gpid)
        assert await adapter.cancel("s1") is True
        await asyncio.wait_for(job, timeout=10)  # ends without raising
        await _assert_gone(gpid)
        assert (await adapter.status("s1")).state == "cancelled"

    asyncio.run(go())


def test_task_harness_execute_cancel_kills_group(tmp_path, monkeypatch):
    adapter, pidfile = _make(TaskHarnessAdapter, tmp_path, monkeypatch)

    async def go():
        job = asyncio.ensure_future(adapter.execute(_spec(tmp_path, "e1")))
        gpid = await _grandchild_pid(pidfile)
        assert _alive(gpid)
        assert await adapter.cancel("e1") is True
        with pytest.raises((asyncio.CancelledError, Exception)):
            await asyncio.wait_for(job, timeout=10)
        await _assert_gone(gpid)

    asyncio.run(go())
