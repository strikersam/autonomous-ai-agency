"""A merge the host dropped is asked for again by the build that is still running."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import httpx
import pytest

from mcp_server.workspace import _child_env
from packages.config import settings
from services import deploy_catchup
from services.deploy_catchup import CHECK_SECONDS, GRACE_SECONDS, MAX_REQUESTS, DeployCatchup

pytestmark = pytest.mark.anyio

OLD, NEW, NEWER = "a" * 40, "b" * 40, "c" * 40
HOOK = "https://hook.test/api/deploy-hooks/id/secret-part"


class _World:
    """GitHub, the host's hook and the clock."""

    def __init__(self) -> None:
        self.master, self.github, self.hook_answer = OLD, 200, 200
        self.now, self.fired, self.auth = 1000.0, 0, []
        self.saved: dict[str, str] | None = {}

    async def read_overrides(self) -> dict[str, str]:
        if self.saved is None:
            raise ConnectionError("storage is down")
        return self.saved

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            assert request.url.path.endswith("/commits/master")
            assert request.headers["accept"] == "application/vnd.github.sha"  # a bare commit id
            self.auth.append(request.headers.get("authorization"))
            return httpx.Response(self.github, text=self.master)
        assert (request.method, str(request.url)) == ("POST", HOOK)
        assert "authorization" not in request.headers
        self.fired += 1
        if self.hook_answer == 0:
            raise httpx.ConnectError(f"cannot reach {HOOK}")
        return httpx.Response(self.hook_answer, headers={"location": HOOK})


@pytest.fixture
def world(monkeypatch) -> _World:
    w = _World()
    real = httpx.AsyncClient
    monkeypatch.setattr(deploy_catchup.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(w.handle), **kw))
    monkeypatch.setattr(deploy_catchup.time, "monotonic", lambda: w.now)
    monkeypatch.setattr(deploy_catchup, "deployed_commit", lambda: OLD)
    monkeypatch.setattr(deploy_catchup.control_overrides, "read_overrides", w.read_overrides)
    monkeypatch.setattr(settings, "gh_pat", "test-pat")
    monkeypatch.setenv("AGENCY_DEPLOY_HOOK_SECRET_URL", HOOK)
    monkeypatch.delenv("DEPLOY_CATCHUP_ENABLED", raising=False)
    return w


async def _rounds(world: _World, catchup: DeployCatchup, seconds: int) -> None:
    for _ in range(seconds // CHECK_SECONDS + 1):
        await catchup.check()
        world.now += CHECK_SECONDS


async def test_a_dropped_merge_is_asked_for_once(world, caplog):
    catchup = DeployCatchup()
    await catchup.check()
    world.master = NEW
    await _rounds(world, catchup, GRACE_SECONDS - CHECK_SECONDS)
    assert world.fired == 0  # a normal deploy gets its time first
    with caplog.at_level(logging.DEBUG):
        await _rounds(world, catchup, 3 * GRACE_SECONDS)
    assert world.fired == 1
    assert "asked the host again" in caplog.text
    assert "secret-part" not in caplog.text
    assert world.auth[0] == "Bearer test-pat"


async def test_an_up_to_date_build_asks_for_nothing(world):
    await _rounds(world, DeployCatchup(), 3 * GRACE_SECONDS)
    assert world.fired == 0


async def test_a_rollback_is_left_alone(world):
    """A build that started behind master was put there on purpose."""
    world.master = NEW
    await _rounds(world, DeployCatchup(), 3 * GRACE_SECONDS)
    assert world.fired == 0


async def test_a_newer_merge_gets_its_own_time_and_request(world):
    catchup = DeployCatchup()
    await catchup.check()
    world.master = NEW
    await _rounds(world, catchup, GRACE_SECONDS - CHECK_SECONDS)
    world.master = NEWER
    await _rounds(world, catchup, GRACE_SECONDS - CHECK_SECONDS)
    assert world.fired == 0
    await _rounds(world, catchup, GRACE_SECONDS)
    assert world.fired == 1


@pytest.mark.parametrize("answer", [403, 302, 500, 0])
async def test_a_refused_request_is_repeated_a_few_times(world, caplog, answer):
    world.hook_answer = answer
    catchup = DeployCatchup()
    await catchup.check()
    world.master = NEW
    with caplog.at_level(logging.DEBUG):
        await _rounds(world, catchup, 4 * GRACE_SECONDS)
    assert world.fired == MAX_REQUESTS
    assert "gave up" in caplog.text
    assert "secret-part" not in caplog.text
    world.master = NEWER
    await _rounds(world, catchup, 4 * GRACE_SECONDS)
    assert world.fired == 2 * MAX_REQUESTS  # a newer merge gets its own requests


@pytest.mark.parametrize("saved", [None, {"DEPLOY_CATCHUP_ENABLED": "false"}])
async def test_a_saved_off_holds_when_it_was_not_applied_at_startup(world, saved):
    world.saved = saved
    catchup = DeployCatchup()
    await catchup.check()
    world.master = NEW
    await _rounds(world, catchup, 3 * GRACE_SECONDS)
    assert world.fired == 0
    world.saved = {"DEPLOY_CATCHUP_ENABLED": "true"}
    await _rounds(world, catchup, CHECK_SECONDS)
    assert world.fired == 1


async def test_a_redirect_does_not_put_the_address_in_the_debug_log(caplog):
    """Over a real connection: a mock transport skips httpcore, which logs headers."""
    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(f"HTTP/1.1 302 Found\r\nLocation: {HOOK}\r\nContent-Length: 0\r\n\r\n".encode())
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        with caplog.at_level(logging.DEBUG):
            async with httpx.AsyncClient(trust_env=False) as client:
                taken = await deploy_catchup._call_hook(client, f"http://127.0.0.1:{port}/secret-part", "b" * 7)
    assert taken is False
    assert "HTTP 302" in caplog.text and "secret-part" not in caplog.text


async def test_no_answer_from_github_is_not_a_dropped_merge(world):
    catchup = DeployCatchup()
    await catchup.check()
    world.master, world.github = "rate limited", 403
    await _rounds(world, catchup, 3 * GRACE_SECONDS)
    assert world.fired == 0


@pytest.mark.parametrize("missing", ["hook", "http", "commit", "switch"])
async def test_it_is_dormant_when_not_set_up(world, monkeypatch, missing):
    if missing == "hook":
        monkeypatch.delenv("AGENCY_DEPLOY_HOOK_SECRET_URL")
    elif missing == "http":
        monkeypatch.setenv("AGENCY_DEPLOY_HOOK_SECRET_URL", HOOK.replace("https", "http"))
    elif missing == "commit":
        monkeypatch.setattr(deploy_catchup, "deployed_commit", lambda: None)
    else:
        monkeypatch.setenv("DEPLOY_CATCHUP_ENABLED", "false")
    assert await DeployCatchup().check() is False
    assert world.auth == []


async def test_the_loop_outlives_an_error_without_quoting_it(monkeypatch, caplog):
    calls: list[int] = []

    async def check(self) -> bool:
        calls.append(1)
        raise RuntimeError(HOOK)

    async def sleep(seconds: float) -> None:
        if len(calls) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(DeployCatchup, "check", check)
    monkeypatch.setattr(deploy_catchup.asyncio, "sleep", sleep)
    with caplog.at_level(logging.DEBUG), pytest.raises(asyncio.CancelledError):
        await deploy_catchup.deploy_catchup_loop()
    assert len(calls) == 2
    assert "RuntimeError" in caplog.text and "secret-part" not in caplog.text


def test_the_hook_is_withheld_from_agent_commands(monkeypatch):
    monkeypatch.setenv("AGENCY_DEPLOY_HOOK_SECRET_URL", HOOK)
    assert HOOK not in _child_env().values()


def test_the_backend_starts_the_loop():
    source = (Path(__file__).resolve().parent.parent / "backend" / "server.py").read_text(encoding="utf-8")
    assert "extra_tasks.append(asyncio.create_task(deploy_catchup_loop()))" in source
