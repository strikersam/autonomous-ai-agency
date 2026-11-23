"""CodeRabbit round three findings on the durable orchestrator queue (PR 2017)."""
from __future__ import annotations

import asyncio
from typing import Any, Callable

import pytest

from packages.config import control_overrides
from packages.runs.lease import RunLease, remaining_s, run_lease_key
from packages.runs.models import RunRecord, RunState
from packages.runs.store import RunStore
from packages.storage.sqlite import SQLiteStore
from services import orchestrator_queue as oq
from services import orchestrator_queue_durable as durable
from services.orchestrator_queue import OrchestratorQueue
from services.orchestrator_queue_durable import ACTOR, DurableLedger, RecordOutcome

KIND = "round3_kind"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("ORCHESTRATOR_QUEUE_DURABLE", raising=False)
    monkeypatch.setattr(oq.runs_settings, "orchestrator_queue_durable", lambda: True)
    monkeypatch.setattr(durable, "_REGISTRY", {})
    yield
    control_overrides.apply_overrides({})


async def _until(cond: Callable[[], bool], timeout: float = 5.0) -> bool:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if cond():
            return True
        await asyncio.sleep(0.01)
    return cond()


async def _seed(store: RunStore, run_id: str, state: RunState, token: int | None, **extra) -> None:
    await store.create(RunRecord(
        run_id=run_id, workflow_id=run_id, state=state, initiated_by=ACTOR, lease_token=token,
        dispatch={"kind": KIND, "payload": {}}, **extra))


# ── follow-up 4663876895: an insert collision is not an admission ───────────────

class _PausingGet:
    """A store view whose first ``get`` returns, then waits for the gate."""

    def __init__(self, store: RunStore) -> None:
        self._store, self.reached, self.gate, self._first = store, asyncio.Event(), asyncio.Event(), True

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    async def get(self, run_id: str):
        rec = await self._store.get(run_id)
        if self._first:
            self._first = False
            self.reached.set()
            await self.gate.wait()
        return rec


async def test_stale_claimant_that_loses_the_insert_race_is_not_admitted():
    store, lease = RunStore(), RunLease()
    paused = _PausingGet(store)
    a = DurableLedger(paused, lease, holder="a")
    b = DurableLedger(store, lease, holder="b")
    task = asyncio.create_task(a.record("race", (KIND, {})))
    await asyncio.wait_for(paused.reached.wait(), 5)
    # A read "no record" and is paused; its lease lapses and B takes over and creates the record.
    await lease.release(run_lease_key("race"), "a", a._tokens["race"])
    assert await b.record("race", (KIND, {})) is RecordOutcome.CLAIMED
    paused.gate.set()
    outcome = await asyncio.wait_for(task, 5)
    assert outcome is RecordOutcome.HELD_ELSEWHERE
    assert "race" not in a._tokens
    rec = await store.get("race")
    assert rec.lease_token == b._tokens["race"] == 2
