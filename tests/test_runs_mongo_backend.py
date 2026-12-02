"""RunStore contract against a real MongoDB (skipped unless MONGO_URL is set and reachable).

CI runs ``mongo:7`` on ``MONGO_URL=mongodb://localhost:27017``. Each test gets its own
database (unique per run) and drops it afterwards.
"""
from __future__ import annotations

import asyncio
import os
import time
import uuid

import pytest

from packages.runs.approvals import ApprovalError, RunApprovals
from packages.runs.artifacts import ArtifactIntegrityError, ArtifactStore
from packages.runs.models import RunRecord, RunState
from packages.runs.store import FencedOut, RunStore
from tests._runs_backends import mongo_store

_URL = os.environ.get("MONGO_URL", "").strip()
_RUN_TAG = uuid.uuid4().hex[:10]


def _reachable() -> str | None:
    """``None`` when MONGO_URL is unset (skip) or a MongoDB answers there; else the failure.

    MONGO_URL set but unreachable is a failure, never a skip: CI must not go green silently.
    """
    if not _URL:
        return "MONGO_URL is not set; the real MongoDB contract runs in CI (mongo:7 service)"
    try:
        from pymongo import MongoClient

        client = MongoClient(_URL, serverSelectionTimeoutMS=1500)
        try:
            client.admin.command("ping")
        finally:
            client.close()
    except Exception as exc:
        return f"MongoDB at MONGO_URL is not reachable ({type(exc).__name__})"
    return None


_PROBLEM = _reachable()
_SKIP = _PROBLEM if not _URL else None
# requires_db: SKIP_DB_TESTS=1 (set by the pre-push hook when no MongoDB answers) skips it
# locally. Other test modules setdefault MONGO_URL at import, so without the marker a
# machine with no MongoDB fails here; CI never sets SKIP_DB_TESTS, so the contract holds.
pytestmark = [pytest.mark.requires_db,
              pytest.mark.skipif(_SKIP is not None, reason=_SKIP or "")]


@pytest.fixture(autouse=True)
def _fail_when_configured_but_unreachable():
    if _URL and _PROBLEM is not None:
        pytest.fail(_PROBLEM)


@pytest.fixture
async def store(request):
    from motor.motor_asyncio import AsyncIOMotorClient

    client = AsyncIOMotorClient(_URL, serverSelectionTimeoutMS=3000)
    name = f"runs_test_{_RUN_TAG}_{uuid.uuid4().hex[:6]}"
    try:
        yield RunStore(mongo_store(client[name]))
    finally:
        await client.drop_database(name)
        client.close()


async def test_create_get_and_fenced_transition(store):
    run = await store.create(RunRecord(company_id="c1", task_id="t1"))
    again = await store.create(RunRecord(run_id=run.run_id, company_id="intruder"))
    assert again.company_id == "c1"
    assert (await store.get(run.run_id)).state is RunState.CREATED
    assert await store.get("nope") is None
    await store.update(run.run_id, {"lease_token": 5})
    with pytest.raises(FencedOut):
        await store.transition(run.run_id, RunState.QUEUED, token=4)
    moved = await store.transition(run.run_id, RunState.QUEUED, token=5)
    assert moved.state is RunState.QUEUED


async def test_get_or_create_is_idempotent_under_10_concurrent_callers(store):
    got = await asyncio.gather(*(
        store.get_or_create("c1", "key-1", lambda: RunRecord(task_id="t")) for _ in range(10)))
    assert len({run.run_id for run, _ in got}) == 1
    assert sum(1 for _, created in got if created) == 1
    assert len(await store.list(company_id="c1")) == 1


async def test_insert_if_absent_and_compare_and_set_with_lt(store):
    table = store.table("scratch")
    assert await table.insert_if_absent("d1", {"n": 1, "exp": 10.0}) is True
    assert await table.insert_if_absent("d1", {"n": 2}) is False
    assert (await table.get("d1"))["n"] == 1
    assert await table.compare_and_set("d1", {"n": 1, "exp": ("lt", 5.0)}, {"n": 9}) is False
    assert await table.compare_and_set("d1", {"n": 1, "exp": ("lt", 11.0)}, {"n": 9}) is True
    assert await table.compare_and_set("d1", {"n": 0}, {"n": 3}, any_of=[{"n": 9}]) is False
    assert await table.compare_and_set("d1", {}, {"n": 4}, any_of=[{"n": 9}, {"n": 0}]) is True
    assert (await table.get("d1"))["n"] == 4
    assert await table.compare_and_set("missing", {}, {"n": 1}) is False


async def test_increment_and_get_is_atomic_under_concurrency(store):
    run = await store.create(RunRecord())
    results = await asyncio.gather(*(store.runs.increment(run.run_id, "spent_tokens", 1)
                                     for _ in range(50)))
    assert sorted(results) == list(range(1, 51))
    assert (await store.get(run.run_id)).spent_tokens == 50
    assert await store.runs.increment("missing", "spent_tokens", 1) is None
    assert await store.runs.increment(run.run_id, "reserved_micro_usd", -0) == 0


async def test_approvals_check_and_expiry(store):
    run = await store.create(RunRecord())
    approvals = RunApprovals(store)
    target = {"repo": "r", "branch": "b"}
    approval_id = await approvals.request(run.run_id, "hash1", target, "deploy")
    assert await approvals.check(run.run_id, "hash1", target) is False  # pending
    await approvals.decide(approval_id, True, "alice")
    assert await approvals.check(run.run_id, "hash1", target) is True
    assert await approvals.check(run.run_id, "hash1", {"repo": "other"}) is False
    with pytest.raises(ApprovalError):
        await approvals.decide(approval_id, False, "bob")
    second = await approvals.request(run.run_id, "hash2", target, "deploy")
    await store.table("run_approvals").compare_and_set(
        second, {"state": "pending"}, {"expires_at": time.time() - 1})
    assert (await approvals.get(second)).state.value == "expired"
    with pytest.raises(ApprovalError):
        await approvals.decide(second, True, "alice")
    assert await approvals.check(run.run_id, "hash2", target) is False


async def test_artifact_hash_is_verified_on_read(store):
    run = await store.create(RunRecord())
    artifacts = ArtifactStore(store)
    ref = await artifacts.put(run.run_id, "out.txt", "hello world")
    assert (await artifacts.get(run.run_id, ref.artifact_id)).content == "hello world"
    assert await artifacts.get("other-run", ref.artifact_id) is None
    await store.table("run_artifacts").compare_and_set(
        ref.artifact_id, {}, {"content_text": "tampered"})
    with pytest.raises(ArtifactIntegrityError):
        await artifacts.get(run.run_id, ref.artifact_id)
