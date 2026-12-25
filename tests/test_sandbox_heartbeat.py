"""A sandbox outlives the time the model takes to answer, and still expires when nobody uses it."""
from __future__ import annotations

import asyncio
import gc

import pytest

from services import e2b_sandbox, sandbox_heartbeat
from services.e2b_config import E2BConfig


class _Commands:
    async def run(self, cmd, timeout=60, background=None):
        return type("R", (), {"stdout": "", "stderr": "", "exit_code": 0})()


class _Sandbox:
    sandbox_id = "sbx"

    def __init__(self):
        self.timeouts, self.killed, self.broken, self.commands = [], 0, False, _Commands()

    async def set_timeout(self, timeout):
        self.timeouts.append(timeout)
        if self.broken:
            raise RuntimeError("api down")

    async def kill(self):
        self.killed += 1


@pytest.fixture
def box(monkeypatch):
    sandbox = _Sandbox()

    async def first_available(configs):
        return sandbox, configs[0]

    monkeypatch.setattr("services.sandbox_providers.open_first_available", first_available)
    monkeypatch.setattr(e2b_sandbox, "is_e2b_sdk_importable", lambda: True)
    monkeypatch.setattr(sandbox_heartbeat, "_EVERY_S", 0.01)
    return sandbox


async def _open():
    return await e2b_sandbox.E2BSandboxSession(E2BConfig(api_key="e2b_x", timeout_sec=660)).open()


async def _beats(box, more=2):
    goal = len(box.timeouts) + more
    for _ in range(200):
        if len(box.timeouts) >= goal:
            return True
        await asyncio.sleep(0.01)
    return False


async def test_it_stays_alive_without_tool_calls_until_it_is_closed(box):
    session = await _open()
    assert await _beats(box) and set(box.timeouts) == {660}
    await session.close()
    await asyncio.sleep(0)
    assert session._heartbeat.cancelled() and box.killed == 1
    assert not await _beats(box, 1)


async def test_a_failed_refresh_does_not_stop_the_next_one(box):
    box.broken = True
    session = await _open()
    assert await _beats(box, 3) and not session._heartbeat.done()
    await session.close()


async def test_a_dropped_session_is_not_kept_alive(box):
    session = await _open()
    beat = session._heartbeat
    del session
    gc.collect()
    await asyncio.wait_for(beat, 2)


async def test_long_unused_it_may_expire_and_a_tool_call_counts_as_use_again(box, monkeypatch):
    monkeypatch.setattr(sandbox_heartbeat, "_MAX_IDLE_S", -1.0)
    session = await _open()
    assert not await _beats(box, 1) and not session._heartbeat.done()
    monkeypatch.setattr(sandbox_heartbeat, "_MAX_IDLE_S", 1800.0)
    await session.call_tool("run_command", {"cmd": "true"})
    assert await _beats(box)
    await session.close()


async def test_a_short_lifetime_is_refreshed_in_time(monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    session = type("S", (), {"_config": E2BConfig(api_key="e2b_x", timeout_sec=30), "_sandbox": None})()
    task = sandbox_heartbeat.start(session)
    monkeypatch.setattr(sandbox_heartbeat.asyncio, "sleep", sleep)
    await task
    assert waits == [10]


@pytest.mark.parametrize("module,name", [("freestyle_sandbox", "FreestyleSandboxShim"), ("instabox_sandbox", "InstaboxSandboxShim")])
async def test_providers_that_count_commands_as_use_get_one(module, name):
    """They have no call to extend the lifetime; an empty method let the idle clock run on."""
    import importlib

    ran = []

    async def run(cmd, timeout=60, background=False):
        ran.append(cmd)

    sandbox = getattr(importlib.import_module(f"services.{module}"), name)(None, "vm-1")
    sandbox.commands.run = run
    await sandbox.set_timeout(660)
    assert ran == ["true"]


async def test_closing_kills_the_sandbox_even_when_the_heartbeat_cannot_be_stopped(box):
    session = await _open()
    session._heartbeat.cancel()

    class _Dead:
        def cancel(self):
            raise RuntimeError("Event loop is closed")

    session._heartbeat = _Dead()
    await session.close()
    assert box.killed == 1


def test_two_refreshes_at_once_do_not_share_a_file():
    from services import hoody_sandbox

    assert hoody_sandbox._EXTEND.count(f"{hoody_sandbox._DEADLINE}.$$") == 2


@pytest.mark.parametrize("module,name", [
    ("freestyle_sandbox", "FreestyleSandboxShim"), ("instabox_sandbox", "InstaboxSandboxShim")])
async def test_a_refresh_that_never_ends_does_not_hold_up_the_tool_call(module, name, monkeypatch):
    import importlib

    async def run(cmd, timeout=60, background=False):
        await asyncio.sleep(3600)

    shim = importlib.import_module(f"services.{module}")
    monkeypatch.setattr(shim, "_REFRESH_LIMIT_S", 0.01)
    sandbox = getattr(shim, name)(None, "vm-1")
    sandbox.commands.run = run
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(sandbox.set_timeout(660), 2)
