"""services/orchestrator_queue_durable.py — durable intent for the orchestrator queue.

``OrchestratorQueue`` holds callables, which cannot be stored. This module stores
the *intent* instead: on enqueue a ``RunRecord`` (QUEUED, same ``run_id``,
``dispatch = {"kind", "payload"}`` redacted JSON) is written and a run lease is taken.
After a restart ``reconcile`` finds queue-owned records still QUEUED or RUNNING whose
lease is free, takes the lease (a new fencing token, so two processes cannot both
re-dispatch one entry) and rebuilds the callable from a registry of job kinds
(``register_job_kind``). An entry that cannot be rebuilt (no descriptor, unknown kind,
payload that no longer validates, attempts exhausted) is marked FAILED with reason
``lost_on_restart`` and a ``lost_on_restart`` run event, so loss is visible.

Limits: the payload is redacted, so a secret in it is not restored (a request's own
``github_token`` is excluded by its model and is not stored); a RUNNING entry is
re-dispatched from the start of its job, which for the workflow orchestrator resumes
from its checkpoints. Every method here never raises: durability must not break the queue.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Container, MutableSet

from packages.config import runs_settings
from packages.runs.lease import RunLease, remaining_s, run_lease_key
from packages.runs.models import RunRecord, RunState
from packages.runs.redaction import redact_value
from packages.lifecycle.machine import IllegalTransition
from packages.runs.store import FencedOut, RunStore
from packages.runs.task_binding import walk

log = logging.getLogger("qwen-proxy")

ACTOR = "system:orchestrator-queue"
LOST = "lost_on_restart"
START_PENDING = "start_pending"  # dispatch marker: RUNNING was written but the start is not confirmed
EXHAUSTED = "redispatch_attempts_exhausted"
_SCAN_LIMIT = 500  # the store's page cap; the query already filters on queue ownership
_SCAN_PAGES = 10   # pages per state: 5000 queue-owned records, so held ones cannot hide old ones
_SETTLE_ATTEMPTS = 3
_SETTLE_BACKOFF_S = 0.05
_FINAL = (RunState.SUCCEEDED, RunState.CANCELLED)  # never re-run; FAILED may be retried
# STARTING is the crash window between QUEUED and RUNNING: the job never ran, so it is a fresh run
_SCANNED = (RunState.QUEUED, RunState.STARTING, RunState.RUNNING)
_monotonic = time.monotonic  # a seam so tests can move the lease clock
_FINAL_OUTCOMES = (RunState.SUCCEEDED, RunState.FAILED)  # what a finished entry settles to


class RecordOutcome(str, Enum):
    """Result of ``DurableLedger.record``; the queue admits only CLAIMED."""

    CLAIMED = "claimed"
    HELD_ELSEWHERE = "held_elsewhere"
    ALREADY_TERMINAL = "already_terminal"
    STORE_UNAVAILABLE = "store_unavailable"

# kind -> factory(payload, run_id) -> (callable, args, kwargs)
JobFactory = Callable[[dict[str, Any], str], tuple[Callable[..., Any], tuple, dict]]
JobSpec = tuple[str, dict[str, Any]]
_REGISTRY: dict[str, JobFactory] = {}


def register_job_kind(kind: str, factory: JobFactory) -> None:
    """Make *kind* re-dispatchable after a restart (the last registration wins)."""
    _REGISTRY[kind] = factory


def build_job(kind: str, payload: dict[str, Any], run_id: str) -> tuple[Callable[..., Any], tuple, dict]:
    """Rebuild the callable of a stored job; ``KeyError`` for an unregistered kind."""
    return _REGISTRY[kind](payload, run_id)


def _tell_resumed(fn: Callable[..., Any], kwargs: dict) -> dict:
    """Pass ``resumed=True`` to a job that declares the parameter: a previous process had started it."""
    try:
        accepts = "resumed" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        accepts = False
    return {**kwargs, "resumed": True} if accepts else kwargs


@dataclass
class Claimed:
    """One entry this process now owns and must run."""

    run_id: str
    fn: Callable[..., Any]
    args: tuple
    kwargs: dict
    created_at: float


class DurableLedger:
    """Records queue entries as runs and claims the orphaned ones after a restart."""

    def __init__(self, store: RunStore, lease: RunLease, holder: str | None = None) -> None:
        self.store, self.lease = store, lease
        self.holder = holder or f"orchestrator-queue-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._tokens: dict[str, int] = {}
        self._renewed: dict[str, float] = {}  # run_id -> monotonic time the lease was last known good
        self._window: dict[str, float] = {}  # run_id -> safe seconds after that time, from the TTL granted
        # settles to retry, lease kept; each bound to the token it was recorded under
        self._pending: dict[str, tuple[int, RunState, str | None]] = {}
        self._cursor: dict[RunState, int] = {}  # per state offset the next reconcile scan resumes at
        self._unstarts: dict[str, int] = {}  # unconfirmed starts (and their token) whose rollback is retried
        self._settling: set[str] = set()  # run ids whose settle is writing right now

    async def record(self, run_id: str, job: JobSpec | None) -> RecordOutcome:
        """Take the run lease, then write or refresh the QUEUED record under it.

        The terminal check happens after the lease is held, so no other owner can settle the
        run between the check and the claim: ``CLAIMED`` (durable, run it), ``HELD_ELSEWHERE``
        (a live process holds the lease, or won the retry), ``ALREADY_TERMINAL`` (finished;
        never run again) or ``STORE_UNAVAILABLE`` (fail closed: the run is not started).
        A FAILED (or timed out) run is retried by moving it to QUEUED with a compare and set
        on its state, so only one instance wins the retry.
        """
        try:
            asked, ttl = _monotonic(), runs_settings.lease_ttl_s()
            token = await self.lease.acquire(run_lease_key(run_id), self.holder, ttl, run_id)
            if token is None:
                log.warning("OrchestratorQueue: run_id=%s is leased elsewhere; not recorded", run_id)
                return RecordOutcome.HELD_ELSEWHERE
            self._hold(run_id, token, asked, ttl)
            existing = await self.store.get(run_id)
            if existing is not None and existing.completion and not existing.is_terminal:
                await self._finish_marked(run_id, token, existing)
                await self._release(run_id)
                return RecordOutcome.ALREADY_TERMINAL
            if existing is not None and existing.is_terminal:
                outcome = await self._retry_terminal(run_id, job, token, existing)
                if outcome is not RecordOutcome.CLAIMED:
                    await self._release(run_id)
                return outcome
            if not await self._write_queued(run_id, job, token, existing):
                await self._release(run_id)
                return RecordOutcome.HELD_ELSEWHERE
            return RecordOutcome.CLAIMED
        except Exception:
            log.warning("OrchestratorQueue: store unavailable for run_id=%s; not started (fail closed)",
                        run_id, exc_info=True)
            await self._release(run_id)
            return RecordOutcome.STORE_UNAVAILABLE
        except BaseException:  # cancelled mid admission: hand the lease back, then propagate
            await self._release(run_id)
            raise

    async def _retry_terminal(self, run_id: str, job: JobSpec | None, token: int,
                              existing: RunRecord) -> RecordOutcome:
        """Claim a retry of a non final terminal run: state to QUEUED, attempt bumped, atomically."""
        if existing.state in _FINAL:
            log.info("OrchestratorQueue: run_id=%s already %s; not recorded", run_id, existing.state.value)
            return RecordOutcome.ALREADY_TERMINAL
        changes: dict[str, Any] = {"state": RunState.QUEUED, "attempt": existing.attempt + 1,
                                   "initiated_by": ACTOR,
                                   "completed_at": None, "failure_reason": None, "completion": None}
        if job:
            changes["dispatch"] = {"kind": job[0], "payload": redact_value(job[1])}
        if not await self._install(run_id, token, changes, expect={"state": existing.state.value}):
            log.warning("OrchestratorQueue: run_id=%s retry was claimed by another instance", run_id)
            return RecordOutcome.HELD_ELSEWHERE
        await self.store.append_event(run_id, "retry_claimed", {
            "from": existing.state.value, "attempt": existing.attempt + 1}, actor=ACTOR)
        # The lease may have moved on while the event was written; revalidate like a first insert.
        if not await self._still_admitted(run_id, token):
            log.warning("OrchestratorQueue: run_id=%s lease moved on during the retry; not recorded", run_id)
            return RecordOutcome.HELD_ELSEWHERE
        return RecordOutcome.CLAIMED

    async def _install(self, run_id: str, token: int, changes: dict[str, Any] | None = None, *,
                       expect: dict[str, Any] | None = None) -> bool:
        """Write *changes* and the lease token only while the stored token is not newer.

        A claimant whose lease expired must not lower the fence a newer holder installed, or
        fenced writes would accept it and refuse the real owner. False when refused.
        """
        return await self.store.update(
            run_id, {**(changes or {}), "lease_token": token}, expect=expect,
            any_of=[{"lease_token": None}, {"lease_token": ("lt", token + 1)}])

    async def _write_queued(self, run_id: str, job: JobSpec | None, token: int,
                            existing: RunRecord | None) -> bool:
        """Store the QUEUED record under *token*; False when a newer token owns the run."""
        dispatch = {"kind": job[0], "payload": redact_value(job[1])} if job else None
        if existing is None:
            payload = job[1] if job else {}
            record = RunRecord(
                run_id=run_id, workflow_id=run_id, state=RunState.QUEUED, initiated_by=ACTOR,
                owner_id=payload.get("user_id"), company_id=payload.get("company_id"),
                dispatch=dispatch, lease_token=token)
            stored = await self.store.create(record)
            if stored is record:
                return await self._still_admitted(run_id, token)
            # Insert collision: the store returned another claimant's record, which did not install
            # our token. Revalidate it like any existing record instead of reporting an admission.
            if stored.is_terminal:
                return False
            existing = stored
        changes: dict[str, Any] = {"initiated_by": ACTOR}
        if dispatch is not None:  # a restore-path enqueue must not erase a stored dispatch
            if (existing.dispatch or {}).get("resumed"):  # nor the record that it already ran once
                dispatch = {**dispatch, "resumed": True}
            changes["dispatch"] = dispatch
        if not await self._install(run_id, token, changes):
            log.warning("OrchestratorQueue: run_id=%s has a newer lease token; not recorded", run_id)
            return False
        await walk(self.store, run_id, RunState.QUEUED, token=token, actor=ACTOR)
        # The walk awaits store reads and an event write; the lease may have moved on meanwhile.
        return await self._still_admitted(run_id, token)

    async def _still_admitted(self, run_id: str, token: int) -> bool:
        """After the first insert: the record still carries *token* and this process still holds the lease.

        ``RunStore.create`` writes an event after the insert, so the lease may have moved on in
        between. Both checks are atomic compare and sets (a fenced no-op update, a renew); False
        means a newer claimant owns the run and this one must not report an admission.
        """
        asked, ttl = _monotonic(), runs_settings.lease_ttl_s()
        if not await self.store.update(run_id, {}, token=token):
            log.warning("OrchestratorQueue: run_id=%s changed hands during its first write; not admitted", run_id)
            return False
        if not await self.lease.renew(run_lease_key(run_id), self.holder, token, ttl):
            log.warning("OrchestratorQueue: run_id=%s lost its lease during its first write; not admitted", run_id)
            return False
        self._hold(run_id, token, asked, ttl)
        return True

    async def is_duplicate(self, run_id: str) -> bool:
        """True when *run_id* is already owned or finished, so enqueueing it again would run it twice.

        Owned: this process holds its lease (queued, running or just reclaimed by ``reconcile``),
        or a live holder elsewhere does. Finished: SUCCEEDED or CANCELLED. A FAILED run may be
        retried and an orphan whose lease is free is the restore path. Never raises.
        """
        if run_id in self._tokens:
            return True
        try:
            rec = await self.store.get(run_id)
            if rec is not None and rec.state in (RunState.SUCCEEDED, RunState.CANCELLED):
                return True
            doc = await self.lease.current(run_lease_key(run_id))
            return bool(doc and doc.get("holder") != self.holder and remaining_s(doc) > 0)
        except Exception:
            log.warning("OrchestratorQueue: duplicate check failed for run_id=%s", run_id, exc_info=True)
            return False

    async def started(self, run_id: str) -> bool:
        """QUEUED to RUNNING, fenced by this process's token; False when this process does not own the run.

        The job must not run on False: the store refused the fenced transition (a newer holder
        owns the run, or the store is unavailable), so running it would execute it twice. While the
        start is unconfirmed the record carries ``start_pending`` in its dispatch; it is cleared only
        once RUNNING and its event are both written, so a RUNNING record that still carries it never
        ran and is not an orphan to resume.
        """
        token = self._tokens.get(run_id)
        if token is None or not await self._mark_start(run_id, token, pending=True):
            return False
        if await self._settle(run_id, RunState.RUNNING, None, release=False) \
                and await self._lease_held(run_id, token) \
                and await self._mark_start(run_id, token, pending=False):
            return True
        await self._unstart(run_id)
        return False

    async def _lease_held(self, run_id: str, token: int) -> bool:
        """Renew the lease right before the job runs; False when this process no longer holds it.

        The fenced RUNNING write checks only the record's token, and a successor takes the lease
        before it installs its token there, so the record alone cannot show that the lease moved on.
        A successful renewal grants a full TTL, so no successor can take it before the job starts.
        """
        asked, ttl = _monotonic(), runs_settings.lease_ttl_s()
        try:
            ok = await self.lease.renew(run_lease_key(run_id), self.holder, token, ttl)
        except Exception:
            log.warning("OrchestratorQueue: could not confirm the lease of run_id=%s at its start", run_id,
                        exc_info=True)
            return False
        if not ok:
            log.warning("OrchestratorQueue: run_id=%s lease moved on before its start; not run", run_id)
            return False
        if self._tokens.get(run_id) == token:
            self._hold(run_id, token, asked, ttl)
        return True

    async def _mark_start(self, run_id: str, token: int, *, pending: bool) -> bool:
        """Set or clear ``dispatch["start_pending"]`` under the fence; False when it was not written."""
        try:
            run = await self.store.get(run_id)
            if run is None:
                return False
            spec = {k: v for k, v in (run.dispatch or {}).items() if k != START_PENDING}
            if pending:
                spec[START_PENDING] = True
            return await self.store.update(run_id, {"dispatch": spec}, token=token)
        except Exception:
            log.warning("OrchestratorQueue: could not mark the start of run_id=%s", run_id, exc_info=True)
            return False

    async def _unstart(self, run_id: str) -> None:
        """Roll a start the job never acted on back to QUEUED, under this process's fence.

        The RUNNING (or STARTING) write may have committed while its evidence (the event, or a
        later read) failed. Left RUNNING, the next claim would take the run for an orphan and
        require a checkpoint it never had. If the store refuses the rollback with an error, the
        rollback stays pending with its lease kept and ``flush_pending`` retries it; should the
        process die first, the ``start_pending`` marker tells the next claim the run never ran.
        """
        token = self._tokens.get(run_id)
        if token is not None and not await self._try_unstart(run_id, token):
            self._unstarts[run_id] = token
            log.error("OrchestratorQueue: run_id=%s start not recorded and not rolled back; keeping its "
                      "lease and retrying", run_id)

    async def _try_unstart(self, run_id: str, token: int) -> bool:
        """One rollback attempt: False only on a store error (a refused fence counts as done)."""
        try:
            await self.store.update(run_id, {"state": RunState.QUEUED, "started_at": None}, token=token,
                                    any_of=[{"state": RunState.STARTING.value},
                                            {"state": RunState.RUNNING.value}])
        except Exception:
            log.warning("OrchestratorQueue: could not roll back the unrecorded start of run_id=%s",
                        run_id, exc_info=True)
            return False
        return True

    async def finished(self, run_id: str, ok: bool, reason: str | None = None) -> None:
        """Settle SUCCEEDED or FAILED (a record already terminal is left alone) and free the lease."""
        await self._settle(run_id, RunState.SUCCEEDED if ok else RunState.FAILED, reason, release=True)

    async def fail(self, run_id: str, reason: str) -> bool:
        """Settle FAILED for a run the supervisor gave up on; the lease stays with the stuck copy.

        Fenced by this process's token: returns False when the store did not take the update
        (the run is held or settled elsewhere), so the caller must not report it failed.
        """
        return await self._settle(run_id, RunState.FAILED, reason, release=False)

    async def discard_late(self, run_id: str, ok: bool, reason: str | None) -> None:
        """Record that a completion arrived after the run was failed, leave the state alone, free the lease."""
        try:
            await self.store.append_event(run_id, "late_completion_discarded",
                                          {"ok": ok, "reason": reason}, actor=ACTOR)
        except Exception:
            log.warning("OrchestratorQueue: could not record late completion of run_id=%s", run_id,
                        exc_info=True)
        await self._release(run_id)

    async def _attempt(self, run_id: str, token: int, target: RunState,
                       reason: str | None) -> bool | None:
        """One fenced write toward *target*: True settled, False refused for good, None store error."""
        try:
            if await self.store.get(run_id) is None:
                return False
            if target in _FINAL_OUTCOMES and not await self.store.update(
                    run_id, {"completion": {"state": target.value, "reason": redact_value(reason)}},
                    token=token):
                raise FencedOut(f"run {run_id}: completion marker refused")
            run = await walk(self.store, run_id, target, token=token, reason=reason, actor=ACTOR)
        except (FencedOut, KeyError, IllegalTransition):
            log.info("OrchestratorQueue: run_id=%s not settled as %s (fenced out or changed)",
                     run_id, target.value)
            return False
        except Exception:
            log.warning("OrchestratorQueue: could not settle run_id=%s as %s", run_id, target.value,
                        exc_info=True)
            return None
        if run is None:
            log.info("OrchestratorQueue: run_id=%s has no path to %s", run_id, target.value)
        return run is not None

    async def _settle(self, run_id: str, target: RunState, reason: str | None, *,
                      release: bool) -> bool:
        """Fenced settle, retried on store errors. With *release*, the lease is freed only once the
        outcome is final; if the store stays down it is kept (and renewed) and the write is retried
        by ``renew_all``, so a finished job is not re-dispatched as an orphan."""
        token = self._tokens.get(run_id)
        if token is None:
            return False
        if release:  # recorded before the first write, so a cancel anywhere below keeps the lease
            self._pending[run_id] = (token, target, reason)
            self._settling.add(run_id)
        try:
            result = await self._write_outcome(run_id, token, target, reason)
        finally:
            self._settling.discard(run_id)
        if result is None and release:
            log.error("OrchestratorQueue: run_id=%s finished but %s could not be written; "
                      "keeping its lease and retrying", run_id, target.value)
            return False
        if release:
            await self._release(run_id)
        return bool(result)

    async def _write_outcome(self, run_id: str, token: int, target: RunState,
                             reason: str | None) -> bool | None:
        """``_attempt`` retried with a backoff; None when every attempt hit a store error."""
        result: bool | None = None
        for attempt in range(_SETTLE_ATTEMPTS):
            result = await self._attempt(run_id, token, target, reason)
            if result is not None:
                break
            if attempt + 1 < _SETTLE_ATTEMPTS:
                await asyncio.sleep(_SETTLE_BACKOFF_S * (attempt + 1))
        return result

    async def flush_pending(self) -> None:
        """Retry the completion writes and start rollbacks that failed; free each lease once final.

        Each item is retried under the token it was recorded with, and only while that token is
        still this process's: an overlapping flush may have settled it and a new claim may hold
        the run id under a newer token, which this stale item must never write to or release.
        """
        for run_id, token in list(self._unstarts.items()):
            if self._unstarts.get(run_id) != token or self._tokens.get(run_id) != token:
                continue
            if await self._try_unstart(run_id, token):
                if self._unstarts.get(run_id) == token:
                    self._unstarts.pop(run_id)
                await self._release_token(run_id, token)
        for run_id, item in list(self._pending.items()):
            if run_id in self._settling or self._pending.get(run_id) != item:
                continue  # its own settle is still writing, or it was settled meanwhile
            token, target, reason = item
            if self._tokens.get(run_id) != token:
                continue
            if await self._attempt(run_id, token, target, reason) is not None:
                await self._release_token(run_id, token)

    async def release(self, run_id: str) -> None:
        """Give up this process's lease on *run_id* (the run stays as recorded), unless its outcome or
        start rollback is still pending: freeing it then would let another claim run the job again.
        ``flush_pending`` frees it once that write is done."""
        if run_id not in self.pending_ids():
            await self._release(run_id)

    async def _release_token(self, run_id: str, token: int) -> None:
        """``_release`` only while *token* is still the one held for *run_id*."""
        if self._tokens.get(run_id) == token:
            await self._release(run_id)

    async def _release(self, run_id: str) -> None:
        token = self._forget(run_id)
        if token is None:  # no lease of ours to give up; a holder only release could clear a newer one
            return
        try:
            await self.lease.release(run_lease_key(run_id), self.holder, token)
        except Exception:
            log.warning("OrchestratorQueue: could not release lease of run_id=%s", run_id, exc_info=True)

    def _hold(self, run_id: str, token: int, asked: float, ttl: float) -> None:
        """Remember the lease token; *asked* is the monotonic time taken before the call that got it,
        so the safe window is never overestimated by the call's own latency. The window comes from
        *ttl*, the TTL that call requested, never from the live setting, which may change later."""
        self._tokens[run_id] = token
        self._renewed[run_id] = asked
        self._window[run_id] = ttl - runs_settings.lease_renew_s()

    def _forget(self, run_id: str) -> int | None:
        """Drop everything held for *run_id* and return its token."""
        self._renewed.pop(run_id, None)
        self._window.pop(run_id, None)
        self._pending.pop(run_id, None)
        self._unstarts.pop(run_id, None)
        return self._tokens.pop(run_id, None)

    def still_owns(self, run_id: str) -> bool:
        """True while this process may still act on *run_id*: it holds a token and the lease was
        renewed recently enough to be safe (less than the TTL minus one renew interval ago).

        Cheap and synchronous (no I/O): a job that ignores cancellation calls it before each side
        effect and stops when it returns False.
        """
        if run_id not in self._tokens:
            return False
        return _monotonic() - self._renewed.get(run_id, 0.0) < self._window.get(run_id, 0.0)

    async def renew_all(self, on_lost: Callable[[str], None] | None = None, *,
                        flush: bool = True) -> list[str]:
        """Extend every lease this process holds; a lost one is forgotten (its fenced writes fail).

        A lease that cannot be renewed (taken over, or errors for the whole safe window) counts as
        lost, so the caller stops executing it before another process can take it over. The
        renewals run concurrently, each bounded by its own timeout, and *on_lost* is called for a
        lease the moment its own renewal settles: one slow store call cannot delay the fencing of
        the others. Returns the run ids whose lease was lost. ``flush=False`` skips the retry of
        pending settlement writes, so a stalled store write cannot delay a renewal pass.
        """
        async def one(run_id: str, token: int) -> str | None:
            # A retry may hold the run id under a newer token by now: this result is not about it.
            if await self._renew_one(run_id, token) or self._tokens.get(run_id) != token:
                return None
            self._forget(run_id)
            if on_lost is not None:
                on_lost(run_id)
            return run_id

        results = await asyncio.gather(*(one(r, t) for r, t in list(self._tokens.items())))
        if flush:
            await self.flush_pending()
        return [run_id for run_id in results if run_id is not None]

    async def _renew_one(self, run_id: str, token: int) -> bool:
        """Renew one lease; False when it was taken over or can no longer be trusted to hold."""
        asked, ttl = _monotonic(), runs_settings.lease_ttl_s()
        try:
            ok = await asyncio.wait_for(
                self.lease.renew(run_lease_key(run_id), self.holder, token, ttl),
                timeout=runs_settings.lease_renew_s())
        except Exception:
            log.warning("OrchestratorQueue: lease renewal failed for run_id=%s", run_id, exc_info=True)
            if self.still_owns(run_id):
                return True
            log.error("OrchestratorQueue: lease of run_id=%s could not be renewed within its safety "
                      "margin; fencing this process off it", run_id)
            return False
        if ok and self._tokens.get(run_id) == token:
            self._renewed[run_id] = asked
            self._window[run_id] = ttl - runs_settings.lease_renew_s()
        else:
            log.warning("OrchestratorQueue: lease of run_id=%s was taken over", run_id)
        return bool(ok)

    async def release_all(self, keep: Container[str] = (), *, flush: bool = True) -> None:
        """Give the leases up (graceful stop) so another process can take the entries at once.

        Leases of *keep* (runs whose callable is still executing here) are retained, and so are
        those of finished runs whose completion could not be written even after one more retry:
        freeing them would let another process run the job again. ``flush=False`` skips that retry
        (a caller that already ran it under its own deadline).
        """
        if flush:
            await self.flush_pending()
        for run_id in list(self._tokens):
            if run_id not in keep and run_id not in self.pending_ids():
                await self._release(run_id)

    def pending_ids(self) -> frozenset[str]:
        """Run ids whose outcome or start rollback is still waiting to be written (leases are kept)."""
        return frozenset(self._pending) | frozenset(self._unstarts)

    async def reconcile(self, skip: Container[str] = (),
                        reserve: MutableSet[str] | None = None,
                        deadline: float | None = None) -> list[Claimed]:
        """Claim queue-owned QUEUED and orphaned RUNNING entries; oldest first. Never raises.

        *reserve* is the queue's in-process claim set: a run_id is added to it before the first
        await of its claim, so a concurrent enqueue of that id is refused, and it is removed
        again when the entry is not claimed. A claimed id stays reserved for the caller.
        *deadline* (``time.monotonic``) stops the pass before its next claim once reached, and
        the claims taken so far are returned: a caller bounded by a timeout receives them instead
        of having its cancel release a whole batch that only took long in total.
        """
        try:
            found = await self._scan()
        except Exception:
            log.warning("OrchestratorQueue: durable scan failed", exc_info=True)
            return []
        claimed: list[Claimed] = []
        try:
            for rec in sorted(found, key=lambda r: r.created_at):
                if rec.initiated_by != ACTOR or rec.run_id in self._tokens or rec.run_id in skip:
                    continue
                if deadline is not None and time.monotonic() >= deadline:
                    log.info("OrchestratorQueue: reconcile deadline reached; the next pass continues")
                    break
                item = await self._claim_reserved(rec.run_id, reserve)
                if item is not None:
                    claimed.append(item)
        except BaseException:  # cancelled: hand back every claim the caller never received
            for item in claimed:
                if reserve is not None:
                    reserve.discard(item.run_id)
                await self._release(item.run_id)
            raise
        return claimed

    async def _claim_reserved(self, run_id: str, reserve: MutableSet[str] | None) -> Claimed | None:
        """Claim one entry with its id reserved first; the reservation is dropped unless it is claimed."""
        if reserve is not None:
            reserve.add(run_id)
        item = None
        try:
            item = await self._claim(run_id)
        except Exception:
            log.warning("OrchestratorQueue: could not claim run_id=%s", run_id, exc_info=True)
            await self._release(run_id)
        except BaseException:  # cancelled mid claim: free the lease, then the id
            try:
                await self._release(run_id)
            finally:
                if reserve is not None:
                    reserve.discard(run_id)
            raise
        if item is None and reserve is not None:
            reserve.discard(run_id)
        return item

    async def _scan(self) -> list[RunRecord]:
        """Queue-owned QUEUED, STARTING and RUNNING records, paged (newest first) so records that are held
        or skipped cannot push an older recoverable one out of the window.

        One pass reads at most ``_SCAN_PAGES`` pages of ``_SCAN_LIMIT`` records per state, from a
        per state cursor left by the previous pass; reaching the end wraps the cursor to zero. A
        backlog deeper than one window is therefore walked over several passes, not truncated.
        """
        found: dict[str, RunRecord] = {}
        for state in _SCANNED:
            for rec in await self._scan_state(state):
                found[rec.run_id] = rec
        return list(found.values())

    async def _scan_state(self, state: RunState) -> list[RunRecord]:
        """One window of *state* records from this state's cursor; moves the cursor on."""
        rows: list[RunRecord] = []
        offset = self._cursor.get(state, 0)
        for _ in range(_SCAN_PAGES):
            page = await self.store.list(state=state, initiated_by=ACTOR, limit=_SCAN_LIMIT, skip=offset)
            rows.extend(page)
            offset += _SCAN_LIMIT
            if len(page) < _SCAN_LIMIT:
                self._cursor[state] = 0  # reached the end: the next pass starts over
                return rows
        self._cursor[state] = offset
        log.warning("OrchestratorQueue: more than %d %s queue records; this pass scanned a window "
                    "of them and the next one continues after it", _SCAN_PAGES * _SCAN_LIMIT, state.value)
        return rows

    async def _claim(self, run_id: str) -> Claimed | None:
        asked, ttl = _monotonic(), runs_settings.lease_ttl_s()
        token = await self.lease.acquire(run_lease_key(run_id), self.holder, ttl, run_id)
        if token is None:
            return None  # a live process owns it, or another restart won
        self._hold(run_id, token, asked, ttl)
        run = await self._fenced_read(run_id, token)
        if run is None:
            await self._release(run_id)
            return None
        if run.completion:
            await self._finish_marked(run_id, token, run)
            await self._release(run_id)
            return None
        # RUNNING with the start marker still set never ran (its start was not confirmed): a fresh run
        orphan = run.state is RunState.RUNNING and not (run.dispatch or {}).get(START_PENDING)
        attempt = run.attempt + 1 if orphan else run.attempt
        if orphan and attempt > runs_settings.max_attempts():
            await self._lose(run_id, token, EXHAUSTED, f"{run.attempt} attempts used")
            return None
        spec = run.dispatch or {}
        try:
            fn, args, kwargs = build_job(str(spec["kind"]), dict(spec.get("payload") or {}), run_id)
        except Exception as exc:
            await self._lose(run_id, token, LOST, f"cannot rebuild job: {type(exc).__name__}: {spec.get('kind')}")
            return None
        if orphan or spec.get("resumed"):
            kwargs = _tell_resumed(fn, kwargs)
        if orphan:  # persisted, so a claim after another restart still requires the checkpoint
            await self.store.update(run_id, {"attempt": attempt, "dispatch": {**spec, "resumed": True}},
                                    token=token)
        await walk(self.store, run_id, RunState.QUEUED, token=token, reason="redispatched_after_restart",
                   actor=ACTOR)
        await self.store.append_event(run_id, "redispatched", {
            "from": run.state.value, "attempt": attempt, "kind": spec.get("kind")}, actor=ACTOR)
        if not await self._still_admitted(run_id, token):  # the walk and events above awaited
            await self._release(run_id)
            return None
        log.warning("OrchestratorQueue: re-dispatching run_id=%s (was %s, attempt %d)", run_id,
                    run.state.value, attempt)
        return Claimed(run_id, fn, args, kwargs, run.created_at or time.time())

    async def _fenced_read(self, run_id: str, token: int) -> RunRecord | None:
        """Install *token* on a still recoverable record, then read it again under the new fence.

        The previous owner can write its completion marker until the install, so the record read
        before it may miss one; only the read after it decides between settling and redispatching.
        None when the run settled since the scan or a newer token owns it.
        """
        run = await self.store.get(run_id)  # re-read: it may have settled since the scan
        if run is None or run.state not in _SCANNED:
            return None
        if not await self._install(run_id, token):
            log.warning("OrchestratorQueue: run_id=%s has a newer lease token; not claimed", run_id)
            return None
        run = await self.store.get(run_id)
        return run if run is not None and run.state in _SCANNED else None

    async def _finish_marked(self, run_id: str, token: int, run: RunRecord) -> None:
        """Settle the outcome a previous owner recorded but did not write; never re-dispatch it."""
        mark = run.completion or {}
        try:
            target = RunState(str(mark.get("state")))
            if not await self._install(run_id, token):
                return
            if await self._attempt(run_id, token, target, mark.get("reason")):
                await self.store.append_event(run_id, "completion_recovered",
                                              {"state": target.value}, actor=ACTOR)
        except Exception:
            log.warning("OrchestratorQueue: could not settle the recorded completion of run_id=%s",
                        run_id, exc_info=True)
        log.warning("OrchestratorQueue: run_id=%s had a recorded completion; not re-dispatched", run_id)

    async def _lose(self, run_id: str, token: int, reason: str, detail: str) -> None:
        log.error("OrchestratorQueue: run_id=%s cannot be re-dispatched (%s): %s", run_id, reason, detail)
        try:
            await walk(self.store, run_id, RunState.FAILED, token=token, reason=reason, actor=ACTOR)
            await self.store.append_event(run_id, LOST,
                                          {"reason": reason, "detail": detail}, actor=ACTOR)
        finally:
            await self._release(run_id)
