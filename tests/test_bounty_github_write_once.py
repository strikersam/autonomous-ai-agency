"""Bounty GitHub writes made inside a run step happen at most once per step (B5)."""
from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest

from packages.bounty import github_client as ghc
from packages.runs import notify_once
from packages.runs import worker as worker_mod
from packages.runs.lease import RunLease, run_lease_key
from packages.runs.models import OperationRecord, RunRecord
from packages.runs.operations import DONE, UNKNOWN, OperationLedger
from packages.runs.store import RunStore
from tests._runs_backends import open_pair


class GitHub:
    """A fake GitHub API: counts writes, answers like the REST API."""

    def __init__(self, status: int = 201) -> None:
        self.posts: list[str] = []
        self.status = status
        self.issues: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            self.posts.append(request.url.path)
            return httpx.Response(self.status, json={"id": 1, "number": 9,
                                                     "html_url": "https://github.com/o/r/issues/9"})
        return httpx.Response(200, json=self.issues)

    def client(self) -> ghc.GitHubClient:
        return ghc.GitHubClient("t", client=httpx.AsyncClient(
            transport=httpx.MockTransport(self.handler), base_url=ghc.API))


@pytest.fixture
async def held(tmp_path: Path):
    async with open_pair("sqlite", tmp_path) as (a, _):
        store = RunStore(a)
        run = await store.create(RunRecord())
        lease = RunLease(a)
        now = time.time()
        token = await lease.acquire(run_lease_key(run.run_id), "w1", 300.0, run.run_id, now=now)
        await store.update(run.run_id, {"lease_token": token, "lease_owner": "w1"})
        bound = worker_mod._CURRENT.set(worker_mod.HeldLease(
            run_id=run.run_id, token=token, lease=lease, holder="w1"))
        try:
            yield store, run.run_id
        finally:
            worker_mod._CURRENT.reset(bound)


async def _step(store, call):
    scope = notify_once.enter_step("track", store)
    try:
        return await call()
    finally:
        notify_once.leave_step(scope)


async def test_outside_a_run_every_write_is_sent():
    gh = GitHub()
    client = gh.client()
    await client.create_issue("o/r", "t", "b", [])
    await client.create_issue("o/r", "t", "b", [])
    assert len(gh.posts) == 2


async def test_a_replayed_step_does_not_open_the_issue_or_comment_again(held):
    store, run_id = held
    gh = GitHub()
    client = gh.client()
    first = await _step(store, lambda: client.create_issue("o/r", "t", "b", ["x"]))
    again = await _step(store, lambda: client.create_issue("o/r", "t", "b", ["x"]))
    assert len(gh.posts) == 1 and first["number"] == 9
    assert again == {"id": 1, "number": 9, "html_url": "https://github.com/o/r/issues/9",
                     "replayed": True}
    await _step(store, lambda: client.comment("o/r", 9, "hello"))
    await _step(store, lambda: client.comment("o/r", 9, "hello"))
    assert len(gh.posts) == 2
    tools = {op.tool for op in await OperationLedger(store).list(run_id)}
    assert tools == {ghc.CREATE_ISSUE_TOOL, ghc.COMMENT_TOOL}


async def test_a_write_github_refused_may_be_written_again(held):
    store, run_id = held
    gh = GitHub(status=422)
    client = gh.client()
    with pytest.raises(ghc.GitHubError):
        await _step(store, lambda: client.create_issue("o/r", "t", "b", []))
    [op] = await OperationLedger(store).list(run_id)
    assert op.state.value == "failed"
    gh.status = 201
    await _step(store, lambda: client.create_issue("o/r", "t", "b", []))
    assert len(gh.posts) == 2


async def test_the_create_issue_reconciler_finds_an_issue_opened_after_the_operation(monkeypatch):
    started = time.time()
    gh = GitHub()
    monkeypatch.setattr(ghc, "_reconcile_client", lambda token: gh.client())
    op = OperationRecord(op_id="r:1", run_id="r", seq=1, tool=ghc.CREATE_ISSUE_TOOL,
                         action_hash="h", target={"repo": "o/r", "title": "Bounty: x"},
                         created_at=started)
    assert await ghc._reconcile_create_issue(op) == UNKNOWN  # nothing there yet
    gh.issues = [{"title": "Bounty: x", "created_at": "2001-01-01T00:00:00Z"}]  # an old one
    assert await ghc._reconcile_create_issue(op) == UNKNOWN
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started + 5))
    gh.issues = [{"title": "Bounty: x", "created_at": iso}]
    assert await ghc._reconcile_create_issue(op) == DONE


async def test_a_github_5xx_is_not_treated_as_nothing_written(held):
    """Verifier note 3: a 502 can arrive after the issue was opened; never write it again."""
    from packages.runs.write_once import UncertainWrite

    store, run_id = held
    gh = GitHub(status=502)
    client = gh.client()
    with pytest.raises(ghc.GitHubError):
        await _step(store, lambda: client.create_issue("o/r", "t", "b", []))
    [op] = await OperationLedger(store).list(run_id)
    assert op.state.value == "executing"
    gh.status = 201
    with pytest.raises(UncertainWrite):
        await _step(store, lambda: client.create_issue("o/r", "t", "b", []))
    assert len(gh.posts) == 1


async def test_a_github_4xx_is_still_a_refusal():
    gh = GitHub(status=422)
    with pytest.raises(ghc.GitHubRefused):
        await gh.client().comment("o/r", 1, "x")


async def test_a_worker_that_lost_the_lease_writes_nothing(tmp_path: Path):
    """Verifier FAIL on de0ac5f6: a stale holder opened the issue without the guard."""
    from packages.runs.store import FencedOut

    async with open_pair("sqlite", tmp_path) as (a, _):
        store = RunStore(a)
        run = await store.create(RunRecord())
        lease = RunLease(a)
        now = time.time()
        token = await lease.acquire(run_lease_key(run.run_id), "w1", 20.0, run.run_id, now=now)
        bound = worker_mod._CURRENT.set(worker_mod.HeldLease(
            run_id=run.run_id, token=token, lease=lease, holder="w1",
            clock=lambda: now + 60))  # w1 stalled past its lease
        try:
            w2 = await lease.acquire(run_lease_key(run.run_id), "w2", 30.0, run.run_id,
                                     now=now + 60)
            await store.update(run.run_id, {"lease_token": w2, "lease_owner": "w2"})
            gh = GitHub()
            with pytest.raises(FencedOut):
                await _step(store, lambda: gh.client().create_issue("o/r", "t", "b", []))
            assert gh.posts == []
        finally:
            worker_mod._CURRENT.reset(bound)
