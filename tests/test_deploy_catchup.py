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

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            assert request.url.path.endswith("/commits/master")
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
