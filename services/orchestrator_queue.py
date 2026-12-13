"""services/orchestrator_queue.py — Async FIFO run queue with concurrency semaphore.

Issue #522: The approve endpoint must return 202 immediately and enqueue
the run instead of executing it inline (which causes timeouts).  A global
concurrency semaphore (default 2) ensures at most N runs execute at once;
the rest wait in a FIFO queue without starvation.

Usage::

    queue = get_orchestrator_queue()
    await queue.enqueue(run_id, fn, *args, **kwargs)
    # Calls fn(*args, **kwargs) when a slot opens, returns immediately.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from packages.config import runs_settings
from services.orchestrator_queue_durable import DurableLedger, JobSpec, RecordOutcome

log = logging.getLogger("qwen-proxy")

_MAX_CONCURRENT = int(os.environ.get("ORCHESTRATOR_MAX_CONCURRENT", "2"))
_ORCHESTRATOR_TIMEOUT_SEC = float(os.environ.get("ORCHESTRATOR_PHASE_TIMEOUT_SEC", "120"))


def _run_timeout() -> float | None:
    """Overall run timeout; none while the operator's self-hosted brain serves (no limits)."""
    from services.operator_brain_live import local_brain_serving
    return None if local_brain_serving() else _ORCHESTRATOR_TIMEOUT_SEC * 11  # generous


_STOP_GRACE_S = 5.0  # how long stop() waits for cancelled tasks before keeping their leases
_HOUSEKEEP_INTERVALS = 10  # renew intervals one settlement retry plus reconcile pass may take


@dataclass
class _QueueEntry:
    run_id: str
    fn: Callable
    args: tuple
    kwargs: dict
    enqueued_at: float = field(default_factory=time.time)
    future: asyncio.Future = field(default_factory=lambda: asyncio.Future())
    # True only for enqueue_and_wait() — fire-and-forget enqueue() entries
    # never have their future awaited, so we must not call set_exception()
    # on them (that triggers asyncio's "Future exception was never
    # retrieved" warning when the future is garbage-collected).
    wait: bool = False
    # True when a durable RunRecord and lease back this entry (ORCHESTRATOR_QUEUE_DURABLE).
    durable: bool = False
    # True when this entry holds its run_id in the queue's in-process claim set.
    claimed: bool = False
    # True once the supervisor failed the run; a late completion must not overwrite that.
    abandoned: bool = False
    # True once a late completion's discard was recorded; a cancel that interrupts that
    # settlement must not append a second, conflicting discard event.
    late_settled: bool = False
    # Set while abandon_active is writing FAILED: a completion that lands during that write
    # waits for the decision instead of settling as an ordinary finish.
    abandoning: asyncio.Future | None = None


class OrchestratorQueue:
    """Async FIFO queue that limits concurrent orchestrator run executions.

    ``approve()`` enqueues a run and returns immediately (the API returns 202).
    A background worker drains the queue, respecting the concurrency limit.
    """

    def __init__(self, max_concurrent: int = _MAX_CONCURRENT, *, store: Any = None,
                 lease: Any = None) -> None:
        self._store, self._lease = store, lease
        self._ledger: DurableLedger | None = None
        self._lease_task: asyncio.Task | None = None
        self._housekeeping: asyncio.Task | None = None  # settlement retry and reconcile, off the renewal path
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._queue: deque[_QueueEntry] = deque()
        self._active: dict[str, asyncio.Task] = {}
        self._running_entries: dict[str, _QueueEntry] = {}
        self._claimed: set[str] = set()  # run_ids queued, active or being admitted
        self._running = False
        self._drain_task: asyncio.Task | None = None
        log.info("OrchestratorQueue: max_concurrent=%d", max_concurrent)

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        # Lease maintenance first: the drain may run a durable entry admitted before start() while
        # the first reconcile is still scanning, and that lease must be renewed (and its loss
        # noticed) from the start. Always started: the durable flag is a live control. A loop
        # kept alive by stop() for a stuck task is reused, not duplicated.
        if self._lease_task is None or self._lease_task.done():
            self._lease_task = asyncio.create_task(self._lease_loop())
        self._drain_task = asyncio.create_task(self._drain_loop())
        log.info("OrchestratorQueue: drain loop started")
        if self.ledger is not None:
            try:
                await self.reconcile()
            except BaseException:  # cancelled or failed: leave the queue startable again
                self._abort_start()
                raise

    def _abort_start(self) -> None:
        """Undo a start whose reconcile failed; a lease loop a running task still needs is kept."""
        self._running = False
        if self._drain_task is not None:
            self._drain_task.cancel()
        if self._lease_task is not None and not self._active and not (
                self._ledger is not None and self._ledger.pending_ids()):
            self._lease_task.cancel()
            self._lease_task = None

    async def stop(self) -> None:
        self._running = False
        if self._drain_task:
            self._drain_task.cancel()
            try:
                await self._drain_task
            except asyncio.CancelledError:
                pass
        tasks = list(self._active.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=_STOP_GRACE_S)
        # A finished task has left _active; what remains ignored the cancel and still executes,
        # so its lease stays held (and renewed by the lease loop) until it ends.
        stuck = set(self._active)
        if self._ledger is not None:
            try:  # bounded: a hung store must not hold shutdown; the lease loop keeps retrying
                await asyncio.wait_for(self._ledger.flush_pending(), timeout=_STOP_GRACE_S)
            except asyncio.TimeoutError:
                log.error("OrchestratorQueue: settlement retry did not finish within %ss at stop", _STOP_GRACE_S)
        unsettled = self._ledger.pending_ids() if self._ledger is not None else frozenset()
        if stuck:
            log.error("OrchestratorQueue: %d task(s) ignored cancellation; keeping their leases: %s",
                      len(stuck), sorted(stuck))
        if unsettled:
            log.error("OrchestratorQueue: %d finished run(s) could not write their outcome; keeping "
                      "their leases and retrying: %s", len(unsettled), sorted(unsettled))
        if not stuck and not unsettled and self._lease_task:
            self._lease_task.cancel()
            self._lease_task = None
        if self._ledger is not None:
            await self._ledger.release_all(keep=stuck, flush=False)  # flushed above, under the deadline
        log.info("OrchestratorQueue: stopped (active=%d queued=%d)", len(self._active), len(self._queue))

    @property
    def ledger(self) -> DurableLedger | None:
        """The durable ledger, or ``None`` while ORCHESTRATOR_QUEUE_DURABLE is off (read live)."""
        if not runs_settings.orchestrator_queue_durable():
            return None
        if self._ledger is None:
            from packages.runs.lease import RunLease
            from packages.runs.store import get_run_store

            store = self._store or get_run_store()
            lease = self._lease or RunLease(getattr(store, "_db", None))
            self._ledger = DurableLedger(store, lease)
        return self._ledger

    async def reconcile(self, deadline: float | None = None) -> list[str]:
        """Re-dispatch durable entries a previous process left QUEUED or RUNNING.

        Returns the run ids this process took over; entries it cannot rebuild are marked
        FAILED ``lost_on_restart`` instead. Never raises.
        """
        ledger = self.ledger
        if ledger is None:
            return []
        try:
            from services import orchestrator_supervisor  # noqa: F401  registers the job kinds
        except Exception:
            log.warning("OrchestratorQueue: job kinds unavailable; entries will be marked lost", exc_info=True)
        claimed = await ledger.reconcile(skip=self._claimed, reserve=self._claimed, deadline=deadline)
        for item in claimed:
            self._claimed.add(item.run_id)
            self._queue.append(_QueueEntry(run_id=item.run_id, fn=item.fn, args=item.args,
                                           kwargs=item.kwargs, durable=True, claimed=True))
        return [item.run_id for item in claimed]

    async def _lease_loop(self) -> None:
        # Outlives stop() while a task ignored its cancellation, so that lease keeps being renewed.
        try:
            while self._running or self._active or (self._ledger and self._ledger.pending_ids()):
                await asyncio.sleep(runs_settings.lease_renew_s())
                try:
                    await self._maintain()
                except Exception:
                    log.warning("OrchestratorQueue: lease maintenance failed", exc_info=True)
        finally:
            if self._housekeeping is not None:
                self._housekeeping.cancel()
        if self._ledger is not None:
            await self._ledger.release_all()

    async def _maintain(self) -> None:
        """One lease pass: renew held leases (even if the flag was turned off meanwhile) and stop
        tasks whose lease was lost; settlement retries and orphan recovery run beside it, never in it."""
        held = self.ledger or self._ledger
        lost: list[str] = []
        if held is not None:
            # _cancel_lost is the only cancellation path: replaying it by run id after the pass
            # could reach a successor that took the id once the lost task had exited.
            lost = await held.renew_all(on_lost=self._cancel_lost, flush=False)
        # A pass that lost a lease does not re-claim at once: the cancelled task has not finished
        # leaving the queue yet, and the next pass sees the settled state.
        reconcile = self._running and not lost and self.ledger is not None
        self._start_housekeeping(reconcile)

    def _start_housekeeping(self, reconcile: bool) -> None:
        """Run the slow work of a pass as a background task; at most one at a time."""
        if self._housekeeping is not None and not self._housekeeping.done():
            return  # the previous pass is still running
        self._housekeeping = asyncio.create_task(self._housekeep(reconcile))

    async def _housekeep(self, reconcile: bool) -> None:
        """Retry pending settlements and reconcile off the renewal path.

        Renewals never wait for it and ``_start_housekeeping`` runs at most one, so a slow pass
        cannot pile up tasks. Its bound is generous (``_HOUSEKEEP_INTERVALS`` renew intervals):
        cancelling a long reconcile releases every claim it had taken, so a tight bound would stop
        a large backlog ever being recovered, while no bound would let one hung store call stop
        settlement retries and recovery for the life of the process.
        """
        bound = _HOUSEKEEP_INTERVALS * runs_settings.lease_renew_s()
        # Reconcile stops claiming at half the bound and hands over what it took: a backlog whose
        # claims are each quick but slow in total is not released wholesale by the timeout below.
        deadline = time.monotonic() + bound / 2
        try:
            await asyncio.wait_for(self._flush_and_reconcile(reconcile, deadline), timeout=bound)
        except asyncio.TimeoutError:
            log.warning("OrchestratorQueue: settlement retry or reconcile hung for %s renew intervals; "
                        "abandoned so the next pass can retry", _HOUSEKEEP_INTERVALS)
        except Exception:
            log.warning("OrchestratorQueue: lease housekeeping failed", exc_info=True)

    async def _flush_and_reconcile(self, reconcile: bool, deadline: float | None = None) -> None:
        if self._ledger is not None:
            await self._ledger.flush_pending()
        if reconcile:
            await self.reconcile(deadline)

    def _cancel_lost(self, run_id: str) -> None:
        """Cancel the local execution of a run whose lease another process may now take over."""
        task = self._active.get(run_id)
        if task is not None and not task.cancelled():
            log.error("OrchestratorQueue: lease of run_id=%s lost; cancelling its local execution", run_id)
            task.cancel()

    async def enqueue(self, run_id: str, fn: Callable, *args: Any,
                      durable_job: JobSpec | None = None, **kwargs: Any) -> bool:
        """Enqueue a run for async execution.  Returns immediately.

        ``fn(*args, **kwargs)`` will be called when a concurrency slot opens.
        The caller should NOT await this — use ``enqueue_and_wait`` if you need
        the result. ``durable_job=(kind, json_payload)`` lets a restart rebuild the
        call through ``register_job_kind``; without it a durable entry lost in a restart
        is marked FAILED ``lost_on_restart``. Returns ``False`` (nothing queued) when
        *run_id* is already queued, running or finished.
        """
        # Claim synchronously, before any await, so two concurrent enqueues cannot both pass.
        if run_id in self._claimed:
            log.warning("OrchestratorQueue: run_id=%s is already queued or running; not enqueued again", run_id)
            return False
        self._claimed.add(run_id)
        entry = _QueueEntry(run_id=run_id, fn=fn, args=args, kwargs=kwargs, claimed=True)
        try:
            admitted = await self._admit(entry, durable_job)
        except BaseException:
            self._claimed.discard(run_id)
            raise
        if not admitted:
            self._claimed.discard(run_id)
            log.warning("OrchestratorQueue: run_id=%s is already running elsewhere or done; not enqueued again", run_id)
            return False
        self._queue.append(entry)
        log.info(
            "OrchestratorQueue: enqueued run_id=%s (queue depth=%d active=%d)",
            run_id, len(self._queue), len(self._active),
        )
        return True

    async def _admit(self, entry: _QueueEntry, job: JobSpec | None) -> bool:
        """Durable admission: False when another owner holds or finished the run."""
        ledger = self.ledger
        if ledger is None:
            return True
        if await ledger.is_duplicate(entry.run_id):
            return False
        # record() takes the lease and checks the terminal state under it: the atomic claim.
        outcome = await ledger.record(entry.run_id, job)
        # Anything but a claim is refused, including STORE_UNAVAILABLE (fail closed: the caller
        # retries later rather than risk a second run).
        entry.durable = outcome is RecordOutcome.CLAIMED
        return entry.durable

    def still_owns(self, run_id: str) -> bool:
        """True while a task of this process may still act on *run_id* (cheap, no I/O).

        A durable entry whose lease could not be renewed within its safety margin (or was taken
        over) answers False; the queue also cancels the task then, but a job that ignores
        cancellation must call this before each side effect and stop on False. A run that is not
        executing here answers False; a non durable entry has no lease to lose and answers True.
        """
        ent = self._running_entries.get(run_id)
        if ent is None:
            return False
        if not ent.durable or self._ledger is None:
            return True
        return self._ledger.still_owns(run_id)

    def is_active(self, run_id: str) -> bool:
        """True while a task of this process is executing *run_id*."""
        return run_id in self._active

    async def cancel_active(self, run_id: str, timeout: float = 2.0) -> bool:
        """Cancel the executing task of *run_id*, wait up to *timeout*, release its claim.

        Returns True when no task of this process runs it any more (so it may be enqueued
        again); False when the task ignored the cancel and is still running.
        """
        task = self._active.get(run_id)
        if task is None:
            return True
        task.cancel()
        await asyncio.wait({task}, timeout=timeout)
        if not task.done():
            log.error("OrchestratorQueue: run_id=%s ignored cancellation; not released", run_id)
            return False
        if self._active.get(run_id) is task:  # cancelled before it ever ran: _execute never cleaned up
            self._active.pop(run_id, None)
            self._running_entries.pop(run_id, None)
            self._claimed.discard(run_id)
            self._semaphore.release()
        if run_id in self._claimed or run_id in self._active:
            return True  # _execute already freed this task's claim; a successor holds the id now
        if self._ledger is not None:
            await self._ledger.release(run_id)
        return True

    async def abandon_active(self, run_id: str, reason: str) -> bool:
        """Fail *run_id* durably while its stuck task keeps running; its late result is discarded.

        Local only: it acts on a task of this process. A run held by another instance is not
        touched here; it is failed by lease expiry and the restart re-dispatch path. Returns
        False when this process is not executing the run, or when the store refused the fenced
        FAILED update (the run is held or settled elsewhere): the caller must not report it failed.
        """
        ent = self._running_entries.get(run_id)
        if ent is None:
            return False
        ent.abandoning = asyncio.get_running_loop().create_future()
        try:
            if ent.durable and self._ledger is not None and not await self._ledger.fail(run_id, reason):
                log.error("OrchestratorQueue: run_id=%s not failed: the store refused the fenced update", run_id)
                return False
            ent.abandoned = True
        finally:
            ent.abandoning.set_result(None)
        log.error("OrchestratorQueue: run_id=%s abandoned (%s); a late result will be discarded", run_id, reason)
        return True

    async def _settle_entry(self, ent: _QueueEntry, ok: bool, reason: str | None = None) -> None:
        ledger = self._ledger if ent.durable else None
        if ledger is None:
            return
        if ent.abandoning is not None:
            await asyncio.shield(ent.abandoning)
        if ent.abandoned:
            if ent.late_settled:
                return
            ent.late_settled = True
            log.warning("OrchestratorQueue: run_id=%s finished late after being failed; result discarded", ent.run_id)
            await ledger.discard_late(ent.run_id, ok, reason)
            return
        await ledger.finished(ent.run_id, ok, reason)

    async def enqueue_and_wait(self, run_id: str, fn: Callable, *args: Any, **kwargs: Any) -> Any:
        """Enqueue a run and return a future that resolves when it completes.

        Not durable, but it shares ``enqueue``'s per run id admission: a *run_id* that is already
        queued, running or being admitted raises ``RuntimeError`` instead of replacing its task.
        """
        if run_id in self._claimed:
            raise RuntimeError(f"run {run_id} is already queued or running")
        self._claimed.add(run_id)
        entry = _QueueEntry(run_id=run_id, fn=fn, args=args, kwargs=kwargs, wait=True, claimed=True)
        self._queue.append(entry)
        log.info(
            "OrchestratorQueue: enqueued run_id=%s (waiting; queue depth=%d active=%d)",
            run_id, len(self._queue), len(self._active),
        )
        return await entry.future

    @property
    def queue_depth(self) -> int:
        return len(self._queue)

    @property
    def active_count(self) -> int:
        return len(self._active)

    def status(self) -> dict[str, Any]:
        return {
            "max_concurrent": _MAX_CONCURRENT,
            "active": self.active_count,
            "queued": self.queue_depth,
            "active_run_ids": list(self._active),
            "queued_run_ids": [e.run_id for e in self._queue],
        }

    async def _execute(self, ent: _QueueEntry) -> None:
        started = time.time()
        ledger = self._ledger if ent.durable else None
        try:
            if ledger is not None and not await ledger.started(ent.run_id):
                # Not the owner (or the store is down): never run without the durable start. The
                # record stays QUEUED/RUNNING for whoever owns it, or for a later reconcile.
                log.error("OrchestratorQueue: run_id=%s not started: no durable ownership", ent.run_id)
                await ledger.release(ent.run_id)
                return
            result = await asyncio.wait_for(
                ent.fn(*ent.args, **ent.kwargs),
                timeout=_run_timeout(),
            )
            if ent.wait and not ent.future.done():
                ent.future.set_result(result)
            await self._settle_entry(ent, True)
        except asyncio.CancelledError:
            # A task the supervisor abandoned may swallow its cancel and finish late; wait_for
            # then re-raises CancelledError, so the late completion must be recorded here.
            if ent.abandoned:
                await self._settle_entry(ent, False, "cancelled")
            raise
        except asyncio.TimeoutError:
            log.error("OrchestratorQueue: run_id=%s timed out after %.0fs", ent.run_id, time.time() - started)
            if ent.wait and not ent.future.done():
                ent.future.set_exception(TimeoutError(f"Run {ent.run_id} timed out"))
            await self._settle_entry(ent, False, "timeout")
        except Exception as exc:
            log.exception("OrchestratorQueue: run_id=%s failed", ent.run_id)
            if ent.wait and not ent.future.done():
                ent.future.set_exception(exc)
            await self._settle_entry(ent, False, f"error: {type(exc).__name__}")
        finally:
            # A cancelled entry (process stop) is deliberately left RUNNING for re-dispatch.
            if self._active.get(ent.run_id) is asyncio.current_task():
                self._active.pop(ent.run_id, None)
                self._running_entries.pop(ent.run_id, None)
            if ent.claimed:
                self._claimed.discard(ent.run_id)
            self._semaphore.release()
            log.info(
                "OrchestratorQueue: run_id=%s completed in %.1fs (remaining: active=%d queued=%d)",
                ent.run_id, time.time() - started, self.active_count, self.queue_depth,
            )

    async def _drain_loop(self) -> None:
        while self._running:
            if not self._queue:
                await asyncio.sleep(0.1)
                continue

            await self._semaphore.acquire()
            try:
                entry = self._queue.popleft()
            except IndexError:
                self._semaphore.release()
                continue

            task = asyncio.create_task(self._execute(entry))
            self._active[entry.run_id] = task
            self._running_entries[entry.run_id] = entry


# ── Singleton ─────────────────────────────────────────────────────────────────

_queue: OrchestratorQueue | None = None


def get_orchestrator_queue() -> OrchestratorQueue:
    global _queue
    if _queue is None:
        _queue = OrchestratorQueue()
    return _queue


def still_owns(run_id: str) -> bool:
    """Module level ``OrchestratorQueue.still_owns`` for jobs: True when no queue exists (no lease)."""
    return True if _queue is None else _queue.still_owns(run_id)


async def start_orchestrator_queue() -> None:
    await get_orchestrator_queue().start()


async def stop_orchestrator_queue() -> None:
    if _queue is not None:
        await _queue.stop()
