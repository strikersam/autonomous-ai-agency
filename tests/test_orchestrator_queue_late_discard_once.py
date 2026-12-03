"""A late completion of an abandoned run records at most one discard event (PR #2038 review)."""
from __future__ import annotations

import asyncio

from services.orchestrator_queue import OrchestratorQueue, _QueueEntry


class _Ledger:
    def __init__(self) -> None:
        self.discards: list[tuple[str, bool, str | None]] = []

    async def discard_late(self, run_id: str, ok: bool, reason: str | None) -> None:
        self.discards.append((run_id, ok, reason))

    async def finished(self, run_id: str, ok: bool, reason: str | None = None) -> None:
        raise AssertionError("an abandoned run must never be settled as finished")


def test_second_settlement_of_an_abandoned_entry_appends_no_second_discard() -> None:
    q = OrchestratorQueue.__new__(OrchestratorQueue)
    ledger = _Ledger()
    q._ledger = ledger

    async def scenario() -> None:
        # Built inside the loop: _QueueEntry's future needs a running event loop.
        ent = _QueueEntry(run_id="L1", fn=lambda: None, args=(), kwargs={}, durable=True)
        ent.abandoned = True
        # The late success records its discard, then a stop() cancel reaches the
        # CancelledError handler, which settles the same entry again.
        await q._settle_entry(ent, True)
        await q._settle_entry(ent, False, "cancelled")

    asyncio.run(scenario())
    assert ledger.discards == [("L1", True, None)]
