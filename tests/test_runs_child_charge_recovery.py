"""A finished child's usage is charged once, even when a crash skips the charge (B13)."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from packages.runs import composer as composer_mod
from packages.runs.composer import Composer
from packages.runs.composition import ChildJob, ChildOutcome, CompositionSpec, Step
from packages.runs.models import RunState
from packages.runs.store import RunStore
from tests._runs_backends import open_pair


class _Crash(Exception):
    """Stands for the worker stopping between the child's result and its charge."""


async def _ten_tokens(job: ChildJob) -> ChildOutcome:
    return ChildOutcome(success=True, output="done", tokens=10, steps=1)


def _spec() -> CompositionSpec:
    return CompositionSpec(steps=[Step(key="a", title="a"), Step(key="b", title="b")],
                           budget={"max_tokens": 5})


@pytest.mark.parametrize("kind", ["memory", "mongo", "sqlite"])
async def test_a_charge_lost_to_a_crash_is_applied_by_recovery_once(kind, tmp_path: Path,
                                                                    monkeypatch):
    async with open_pair(kind, tmp_path) as (a, _):
        store = RunStore(a)
        first = Composer(store, _ten_tokens, cancel_poll_s=0.01)
        root = await first.start(_spec())
        real = Composer._charge

        async def crash_once(self, ctx, run_id, outcome):
            raise _Crash()

        monkeypatch.setattr(Composer, "_charge", crash_once)
        with pytest.raises(_Crash):
            await first.run(root.run_id, _spec())
        child = next(r for r in await store.list(parent_run_id=root.run_id, limit=10))
        assert child.state is RunState.SUCCEEDED
        assert (await store.get(root.run_id)).spent_tokens == 0  # the charge was lost

        monkeypatch.setattr(Composer, "_charge", real)
        await store.update(root.run_id, {"state": RunState.RUNNING})
        res = await Composer(store, _ten_tokens, cancel_poll_s=0.01).run(root.run_id, _spec())
        after = await store.get(root.run_id)
        assert after.spent_tokens == 10 and res.state != "succeeded"  # charged, cap passed
        assert "b" not in res.results or res.results["b"].state != "succeeded"

        # Charging the same child again (another recovery pass) adds nothing.
        stored = await store.runs.get(child.run_id)
        assert stored["step_result"]["usage"]["tokens"] == 10
        from packages.runs import budget as run_budget

        with pytest.raises(run_budget.BudgetExhausted):
            await run_budget.charge(store, child.run_id, tokens=10, steps=1,
                                    charge_id=child.run_id)
        assert (await store.get(root.run_id)).spent_tokens == 10
        assert (await store.get(child.run_id)).spent_tokens == 10


async def test_a_charge_without_an_id_still_adds_every_time():
    store = RunStore()
    root = await store.create(composer_mod.RunRecord())
    from packages.runs import budget as run_budget

    await run_budget.charge(store, root.run_id, tokens=3)
    await run_budget.charge(store, root.run_id, tokens=3)
    assert (await store.get(root.run_id)).spent_tokens == 6
