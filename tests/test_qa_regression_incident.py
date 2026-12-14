"""tests/test_qa_regression_incident.py — the durable QA investigation demo workflow.

Runs the real workflow under ``CompositionWorker`` on SQLite in its labelled
deterministic mode (no model): it parks for approval holding no worker, publishes the
report exactly once through the operation ledger, and a worker killed after the
publish landed — but before the step was recorded — is recovered without publishing
twice. The local-model path is exercised by ``scripts/demo_durable_qa.py``.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from packages.runs.composer import Composer
from packages.runs.lease import RunLease, run_lease_key
from packages.runs.operations import OperationLedger
from packages.runs.reference_workflows import qa_regression_incident as qa
from packages.runs.store import FencedOut, RunStore
from packages.runs.worker import CompositionWorker, current_lease
from tests._runs_backends import open_pair


class Clock:
    def __init__(self) -> None:
        self.now = 2_000_000.0

    def __call__(self) -> float:
        return self.now


async def _approve(store, run_id, step="approve", approve=True):
    """Decide the open approval the worker requested, the way the API does."""
    from packages.runs import composition_approvals

    [pending] = await composition_approvals.pending(store, run_id)
    assert pending.target["step"] == step
    await composition_approvals.decide(store, run_id, pending.approval_id, approve, "operator:test")


@pytest.fixture
async def pair(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(qa, "OUTBOX", tmp_path / "outbox")
    monkeypatch.setenv("RUNS_RECOVERY_ENABLED", "true")
    async with open_pair("sqlite", tmp_path) as (a, b):
        yield RunStore(a), RunStore(b), a, b


def _worker(store, db, wid, clock):
    return CompositionWorker(store, lease=RunLease(db), worker_id=wid, ttl_s=30, renew_s=10,
                             clock=clock)


async def _executions(store: RunStore, root: str) -> list[str]:
    out = []
    for child in await store.list(parent_run_id=root, limit=100):
        out += [e.data["step"] for e in await store.list_events(child.run_id)
                if e.kind == "step_executed"]
    return sorted(out)


@pytest.mark.asyncio
async def test_deterministic_run_parks_for_approval_then_publishes_once(pair, tmp_path):
    s1, _, d1, _ = pair
    w = _worker(s1, d1, "w1", Clock())
    run = await w.submit(qa.WORKFLOW, {"mode": "deterministic"})
    assert (await w.tick()).outcomes[run.run_id] == "waiting_for_approval"
    await _approve(s1, run.run_id)
    assert (await w.tick()).outcomes[run.run_id] == "succeeded"
    report = (tmp_path / "outbox" / f"{run.run_id}.json").read_text(encoding="utf-8")
    assert "deterministic (no model)" in report  # labelled, never passed off as a model
    findings = {f["test"]: f["classification"]
                for f in json.loads(report)["report"]["findings"]}
    assert findings == {
        "checkout total applies 10% promo": "application_defect",
        "cart badge counts items": "application_defect",
        "search debounces input": "flaky_test",
        "product images load": "infrastructure_failure",
    }
    causes = json.loads(report)["root_causes"]
    assert {c["test"] for c in causes if c["cause"].strip()} == {
        "checkout total applies 10% promo", "cart badge counts items"}
    ops = await OperationLedger(s1).list(run.run_id)
    assert [o.state.value for o in ops] == ["committed"]
    done = await s1.get(run.run_id)
    assert done.checkpoint_ref == f"run_checkpoints/{run.run_id}"


@pytest.mark.asyncio
async def test_findings_classify_and_correlate_the_fixture():
    rows = qa.correlate(qa.Regression())
    assert rows["checkout total applies 10% promo"] == ["a1c9e02"]
    assert rows["cart badge counts items"] == ["b77d310"]
    assert rows["search debounces input"] == []


@pytest.mark.asyncio
async def test_publish_needs_the_worker_lease(pair, tmp_path):
    s1, *_ = pair
    assert current_lease() is None
    with pytest.raises(FencedOut, match="needs the worker's lease"):
        await qa.publish_once(s1, "run_x", tmp_path / "x.json", "{}")
    assert not (tmp_path / "x.json").exists()


@pytest.mark.asyncio
async def test_crash_after_publish_is_recovered_without_publishing_twice(pair, tmp_path,
                                                                        monkeypatch):
    s1, s2, d1, d2 = pair
    clock = Clock()
    w1 = _worker(s1, d1, "w1", clock)
    run = await w1.submit(qa.WORKFLOW, {"mode": "deterministic"})
    await w1.tick()
    await _approve(s1, run.run_id)

    real_publish = qa.IncidentWorkflow._publish
    landed = asyncio.Event()

    async def publish_then_hang(self, job):
        out = await real_publish(self, job)  # the side effect lands and the ledger commits...
        landed.set()
        await asyncio.Event().wait()  # ...and the process dies before the step settles
        return out

    monkeypatch.setattr(qa.IncidentWorkflow, "_publish", publish_then_hang)
    crashed = asyncio.create_task(w1.tick())
    await asyncio.wait_for(landed.wait(), 30)
    crashed.cancel()  # in process stand in for a kill; scripts/demo_durable_qa.py kills a real one
    await asyncio.gather(crashed, return_exceptions=True)
    await s1.update(run.run_id, {"state": "running", "lease_owner": "w1"})  # as a kill leaves it
    await RunLease(d1)._table.compare_and_set(run_lease_key(run.run_id), {},
                                              {"holder": "w1", "expires_at": clock.now + 30})
    monkeypatch.setattr(qa.IncidentWorkflow, "_publish", real_publish)
    target = tmp_path / "outbox" / f"{run.run_id}.json"
    first = target.stat().st_mtime_ns

    clock.now += 120  # w1's lease expires; w2 takes over
    w2 = _worker(s2, d2, "w2", clock)
    report = await w2.tick()
    assert report.outcomes.get(run.run_id) == "succeeded", report
    ops = await OperationLedger(s2).list(run.run_id)
    assert [o.state.value for o in ops] == ["committed"]  # one publish, never two
    assert target.stat().st_mtime_ns == first
    runs = await _executions(s2, run.run_id)
    for step in ("intake", "triage", "correlate", "evidence", "root_cause", "consolidate", "verify"):
        assert runs.count(step) == 1, (step, runs)


@pytest.mark.asyncio
async def test_verify_rejects_an_application_defect_with_an_empty_cause(pair):
    """A model that answers with nothing must not pass verification into approval."""
    from packages.runs.composition import ChildJob, Step

    s1, _, d1, _ = pair
    w = _worker(s1, d1, "w1", Clock())
    run = await w.submit(qa.WORKFLOW, {"mode": "deterministic"})
    await w.tick()
    [consolidate] = [c for c in await s1.list(parent_run_id=run.run_id)
                     if c.phase == "step:consolidate"]
    good = (await s1.runs.get(consolidate.run_id))["step_result"]["output"]
    wf = qa.IncidentWorkflow(s1, {"mode": "deterministic"})

    def job(body):
        return ChildJob(run_id="c", task_id="", parent_run_id=run.run_id, depth=1,
                        step=Step(key="verify", title="verify"), prior={"consolidate": body})

    assert (await wf._verify(job(good))).success  # the deterministic rule output is valid
    empty = {**good, "root_causes": [{**c, "cause": "  "} for c in good["root_causes"]]}
    outcome = await wf._verify(job(empty))
    assert not outcome.success
    assert any("no root cause" in d for d in outcome.output["defects_found"])
