"""tests/test_runs_sqlite_read_after_write.py — regression: composer children settle on SQLite.

Before the fix, ``SqliteTable.get`` read through a pooled reader connection that could
return a run as it was before this process's own last commit. ``walk`` then read a
child that had just moved to ``verifying`` as ``running``, the move on to ``succeeded``
was refused as illegal, and every child was left in ``verifying`` — so the composer's
restart safety (reuse finished children) silently did not hold on SQLite. Reproduced
10 out of 10 times on the pre-fix code.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from packages.runs.composer import Composer
from packages.runs.composition import ChildOutcome, CompositionSpec, Step
from packages.runs.store import RunStore
from packages.storage.sqlite import SQLiteStore


async def _ok(job):
    return ChildOutcome(success=True, output={"step": job.step.key})


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", range(5))
async def test_every_child_reaches_succeeded_on_sqlite(tmp_path: Path, attempt: int):
    db = SQLiteStore(str(tmp_path / f"runs{attempt}.db"))
    try:
        store = RunStore(db)
        spec = CompositionSpec(name="regression", steps=[Step(key="a", title="a"),
                                                         Step(key="b", title="b")])
        composer = Composer(store, _ok)
        root = await composer.start(spec)
        result = await composer.run(root.run_id, spec)
        assert result.state == "succeeded"
        children = await store.list(parent_run_id=root.run_id)
        assert sorted(c.state.value for c in children) == ["succeeded", "succeeded"]
    finally:
        await db.close()
