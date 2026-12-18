"""packages/runs/budget.py — one budget per run tree, charged by every descendant.

The budget lives on the ROOT run (``RunRecord.budget``: ``max_cost_usd``,
``max_tokens``, ``max_steps``; a missing key is unlimited). Spend is kept in
three integer counters on the root record (micro dollars, tokens, steps) that
``charge`` advances with the store's atomic increment, so concurrent children
can never lose an update. A charge that takes the root past a limit raises
``BudgetExhausted`` and cancels the whole tree. The charge that crosses the
line is kept (a call already paid for is recorded); every later charge raises
again, so no work continues once a limit is hit.

Cost reservation (``try_reserve`` / ``release_reservation``): a charge arrives after the
work ran, so parallel children could each pass the cap check and overspend together. Before
a child starts, the composer reserves its estimated cost on the root's ``reserved_micro_usd``
counter (atomic increment, rolled back when ``spent + reserved`` would pass the cap) and
refuses to start the child otherwise. The estimate is the step's ``estimated_cost``, else the
largest child cost observed so far, else (nothing known yet) the whole remaining cap, so the
first unknown child runs alone and later ones reserve its observed cost. Only
``max_cost_usd`` is reserved; tokens and steps are still enforced by ``charge``. The
reservation is released when the child settles, as its actual cost is charged.

The honest bound: a child's cost is only known when it ends (no per call attribution reaches
the run), so an admitted child can still cost more than it reserved. The ledger is never
clamped: every child charges its TRUE cost to the root and to its own record. Overspend is
bounded by the in flight children's excess over their reservations, recorded truthfully; the
composer emits an ``overspend`` event for each excess and admissions stop at the first
one. True spend over ``max_cost_usd`` ends the root failed (``budget_exhausted``).
"""
from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from typing import Any

from packages.runs.models import RunRecord
from packages.runs.store import FencedOut, RunStore
from packages.runs.tree import cancel_tree

log = logging.getLogger("qwen-proxy")

ACTOR = "system:run-budget"
_MICRO = 1_000_000
# budget key -> (counter field on the root, scale applied to the charge)
_LIMITS = {"max_cost_usd": ("spent_micro_usd", _MICRO), "max_tokens": ("spent_tokens", 1),
           "max_steps": ("spent_steps", 1)}


class BudgetExhausted(RuntimeError):
    """A charge took the run tree past a limit of its root budget."""

    def __init__(self, root_run_id: str, limit: str, remaining: "Remaining") -> None:
        super().__init__(f"run {root_run_id}: budget exhausted ({limit})")
        self.root_run_id, self.limit, self.remaining = root_run_id, limit, remaining


@dataclass(frozen=True)
class Remaining:
    """What is left of each limit (``None`` for a limit the root does not set)."""

    cost_usd: float | None = None
    tokens: int | None = None
    steps: int | None = None


def _limit(budget: dict[str, Any], key: str) -> float | None:
    value = budget.get(key)
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _remaining(root: RunRecord) -> Remaining:
    left: dict[str, float | None] = {}
    for key, (field, scale) in _LIMITS.items():
        cap = _limit(root.budget, key)
        left[key] = None if cap is None else cap - getattr(root, field) / scale
    return Remaining(cost_usd=left["max_cost_usd"],
                     tokens=None if left["max_tokens"] is None else int(left["max_tokens"]),
                     steps=None if left["max_steps"] is None else int(left["max_steps"]))


def exceeded(root: RunRecord) -> str | None:
    """The first budget key the root's spend is over, or ``None``."""
    for key, (field, scale) in _LIMITS.items():
        cap = _limit(root.budget, key)
        if cap is not None and getattr(root, field) / scale > cap:
            return key
    return None


async def root_of(store: RunStore, run_id: str) -> RunRecord:
    """The root run of *run_id*'s tree. ``KeyError`` for an unknown run."""
    run = await store.get(run_id)
    if run is None:
        raise KeyError(run_id)
    if run.root_run_id and run.root_run_id != run.run_id:
        root = await store.get(run.root_run_id)
        if root is not None:
            return root
    return run


def _charge_mark(charge_id: str, field: str) -> str:
    """The field that records *charge_id*'s *field* as charged (a safe field name)."""
    if re.fullmatch(r"[A-Za-z0-9_]{1,80}", charge_id) is None:
        charge_id = hashlib.sha256(charge_id.encode("utf-8")).hexdigest()[:32]
    return f"charged__{charge_id}__{field}"


async def _advance(store: RunStore, root_id: str, field: str, by: int,
                   charge_id: str | None = None) -> None:
    """Add *by* to *field*; with *charge_id*, at most once per charge, field and target.

    The marker is written in the same atomic increment, so a retry after a crash adds
    what was not yet added and never adds anything twice.
    """
    if by <= 0:
        return
    if charge_id is None:
        if await store.runs.increment(root_id, field, by) is None:
            raise KeyError(root_id)
        return
    mark = _charge_mark(charge_id, field)
    if await store.runs.increment(root_id, field, by, expect={mark: None},
                                  set_={mark: True}) is None:
        if await store.runs.get(root_id) is None:
            raise KeyError(root_id)
        # else: an earlier pass already charged it


async def charge(store: RunStore, run_id: str, *, cost_usd: float = 0.0, tokens: int = 0,
                 steps: int = 0, task_store: Any = None,
                 charge_id: str | None = None) -> Remaining:
    """Charge the ROOT of *run_id*'s tree and return what is left.

    With *charge_id* (a finished child's run id) the charge is applied at most once,
    however often it is repeated, so recovery can safely charge it again.
    Raises ``BudgetExhausted`` (after cancelling the tree) when a limit is crossed,
    and on every later charge to an exhausted tree.
    """
    root = await root_of(store, run_id)
    micro = round(max(cost_usd, 0.0) * _MICRO)
    for target in {root.run_id, run_id}:  # the root ledger, and the charging run's own record
        await _advance(store, target, "spent_micro_usd", micro, charge_id)
        await _advance(store, target, "spent_tokens", max(int(tokens), 0), charge_id)
        await _advance(store, target, "spent_steps", max(int(steps), 0), charge_id)
    root = await root_of(store, root.run_id)
    over = exceeded(root)
    if over is None:
        return _remaining(root)
    flagged = await cancel_tree(store, root.run_id, reason=f"budget exhausted ({over})",
                                actor=ACTOR, task_store=task_store)
    if flagged:
        await store.append_event(root.run_id, "budget_exhausted", {
            "limit": over, "charged_by": run_id, "cancelled_runs": len(flagged),
        }, actor=ACTOR)
        log.warning("run %s: budget exhausted (%s); cancelled %d runs", root.run_id, over,
                    len(flagged))
    raise BudgetExhausted(root.run_id, over, _remaining(root))


async def remaining(store: RunStore, run_id: str) -> Remaining:
    """What is left of the tree's budget, without charging."""
    return _remaining(await root_of(store, run_id))


def cost_cap_micro(root: RunRecord) -> int | None:
    """The root's ``max_cost_usd`` in micro dollars, or ``None`` when it sets no cost cap."""
    cap = _limit(root.budget, "max_cost_usd")
    return None if cap is None else round(cap * _MICRO)


async def try_reserve(store: RunStore, root_id: str, estimate_micro: int | None,
                      *, token: int | None = None) -> int | None:
    """Reserve *estimate_micro* (``None``: the whole remaining cap) on the root's cost cap.

    Returns the micro dollars reserved (0 when the root has no cost cap), or ``None`` when
    ``spent + reserved + estimate`` would pass the cap. The increment is atomic; a refusal
    rolls it back, so concurrent callers never hold more than the cap between them.

    With *token* (the composer's lease fence) the counter changes only while the root's
    ``lease_token`` is still that token, so a composer that lost the root cannot add to
    or take from the reservations of the one that replaced it. ``FencedOut`` then.
    """
    root = await store.get(root_id)
    cap = cost_cap_micro(root) if root is not None else None
    if root is None or cap is None:
        return 0
    if root.spent_micro_usd >= cap:
        return None
    est = max(cap - root.spent_micro_usd, 0) if estimate_micro is None else max(estimate_micro, 0)
    reserved = await _add(store, root_id, est, token) if est else None
    fresh = await store.get(root_id)
    held = int(reserved if reserved is not None else (fresh.reserved_micro_usd if fresh else 0))
    if fresh is not None and fresh.spent_micro_usd + held > cap:
        await release_reservation(store, root_id, est, token=token)
        return None
    return est


async def release_reservation(store: RunStore, root_id: str, micro: int,
                              *, token: int | None = None) -> None:
    """Give back a reservation taken by ``try_reserve`` (fenced by *token* as there)."""
    if micro > 0:
        await _add(store, root_id, -micro, token)


async def _add(store: RunStore, root_id: str, micro: int, token: int | None) -> int | None:
    """Change the root's reservation counter, only while *token* holds the root."""
    if token is None:
        return await store.runs.increment(root_id, "reserved_micro_usd", micro)
    value = await store.runs.increment(root_id, "reserved_micro_usd", micro,
                                       expect={"lease_token": token})
    if value is None:
        raise FencedOut(f"run {root_id}: lease token {token} is no longer current")
    return value
