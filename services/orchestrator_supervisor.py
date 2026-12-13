"""services/orchestrator_supervisor.py — Deterministic Supervisor

Issue #522: A plain-code periodic coroutine that handles:
  - Re-queuing stalled runs (heartbeat timeout)
  - Re-filing failed runs (auto-retry eligible)
  - Recreating cadences (scheduled tasks that should fire)
  - Verifying PRs (polling GitHub for merged/closed PRs)
  - Emitting P1 alerts via the activity feed

CRITICAL: This supervisor runs with ZERO LLM dependency.  All triage logic
is deterministic rule-based code — it works even when every LLM provider
is down.  This is the autonomy safety net.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from typing import Any

from services.workflow_run_guards import revoke_attempt

log = logging.getLogger("qwen-proxy")

_SUPERVISOR_INTERVAL_SEC = int(os.environ.get("SUPERVISOR_INTERVAL_SEC", "30"))
_STALL_TIMEOUT_SEC = int(os.environ.get("ORCHESTRATOR_STALL_TIMEOUT_SEC", "90"))
_MAX_RETRIES = int(os.environ.get("ORCHESTRATOR_MAX_RETRIES", "3"))

WORKFLOW_EXECUTE = "workflow_execute"


def workflow_execute_job(req: Any) -> tuple[str, dict[str, Any]] | None:
    """The durable description of ``orchestrator.execute(req, resume_run_id=...)``.

    ``req`` is an ``ExecutionRequest``; its ``github_token`` is excluded from the dump, so a
    re-dispatched run acts without the caller's token. ``None`` when *req* has no dump.
    """
    dump = getattr(req, "model_dump", None)
    return (WORKFLOW_EXECUTE, dump(mode="json")) if callable(dump) else None


def _rebuild_workflow_execute(payload: dict[str, Any], run_id: str):
    from services.workflow_orchestrator import ExecutionRequest

    orchestrator = OrchestratorSupervisor._get_orchestrator()
    if orchestrator is None:
        raise RuntimeError("workflow orchestrator unavailable")
    return _resume_workflow, (orchestrator, ExecutionRequest.model_validate(payload), run_id), {}


class WorkflowRunFailed(RuntimeError):
    """``execute`` returned a failed ``WorkflowRun`` (refusal, quota, exhausted retries): the queued job failed."""


class CheckpointUnavailable(RuntimeError):
    """A run a previous process had started has no loadable checkpoint; it must not restart blank."""


def _latest_request(req: Any, run: Any) -> Any:
    """The request to execute: the checkpoint's when it has one (``update_task`` writes a redirect
    only there, after the dispatch payload was stored), else the dispatched *req*.

    The checkpoint request is rebuilt from its credential free dump; the only credential of a
    request, ``github_token``, is never read from a checkpoint and stays the dispatched one.
    """
    saved = getattr(run, "_request", None)
    dump = getattr(saved, "model_dump", None)
    if not callable(dump):
        return req
    try:
        latest = type(req).model_validate(dump(mode="json"))
    except Exception:
        log.warning("OrchestratorSupervisor: checkpoint request is invalid; using the dispatched one",
                    exc_info=True)
        return req
    latest.github_token = getattr(req, "github_token", None)
    return latest


async def execute_workflow_job(execute: Any, req: Any, *, resume_run_id: str) -> Any:
    """Queue callable for a fresh workflow: ``execute`` plus the failure translation.

    ``execute`` reports a refusal (kill switch, quota, exhausted retries) by returning a failed
    run, which the queue would settle as SUCCEEDED; raising ``WorkflowRunFailed`` settles it FAILED.
    ``execute`` itself keeps its direct return contract.
    """
    run = await execute(req, resume_run_id=resume_run_id)
    _raise_if_failed(run, resume_run_id)
    return run


def _raise_if_failed(run: Any, run_id: str) -> None:
    if getattr(run, "status", None) == "failed":  # execute() reports a refusal by return, not by raising
        raise WorkflowRunFailed(f"run {run_id} failed: {getattr(run, 'error', None)}")


async def _resume_workflow(orchestrator: Any, req: Any, run_id: str, resumed: bool = False) -> Any:
    """Resume *run_id* from its checkpoint (it may be absent from this process's memory).

    *resumed* is set by the queue when a previous process had already started the run. If its
    checkpoint cannot be loaded, ``execute`` would start a blank run under the same id and repeat
    finished phases, so the entry fails with ``CheckpointUnavailable`` instead.
    """
    try:
        run = await orchestrator.load_checkpointed_run(run_id, refresh=True) if resumed \
            else await orchestrator.load_checkpointed_run(run_id)
    except Exception as exc:
        log.warning("OrchestratorSupervisor: checkpoint of run %s failed to load", run_id, exc_info=True)
        if resumed:
            raise CheckpointUnavailable(f"checkpoint of run {run_id} could not be loaded") from exc
        run = None
    if resumed and run is None:
        raise CheckpointUnavailable(f"run {run_id} was running but has no checkpoint to resume from")
    return await execute_workflow_job(orchestrator.execute, _latest_request(req, run),
                                      resume_run_id=run_id)


async def resume_restored_job(orchestrator: Any, req: Any, run_id: str) -> Any:
    """Queue callable for a run restored at startup: a takeover, so once the queue has claimed
    the run it re-reads the checkpoint (the startup snapshot may predate the previous owner's
    last phase) and fails closed when that checkpoint cannot be loaded.
    """
    return await _resume_workflow(orchestrator, req, run_id, resumed=True)


def register_queue_jobs() -> None:
    """Register the job kinds the orchestrator queue may re-dispatch after a restart."""
    from services.orchestrator_queue_durable import register_job_kind

    register_job_kind(WORKFLOW_EXECUTE, _rebuild_workflow_execute)


register_queue_jobs()


@dataclass
class SupervisorState:
    running: bool = False
    last_tick: float = 0.0
    stalled_recovered: int = 0
    failed_retried: int = 0
    alerts_emitted: int = 0
    ticks: int = 0


class OrchestratorSupervisor:
    """Deterministic supervisor for the orchestrator.

    Runs as a background coroutine.  Every SUPERVISOR_INTERVAL_SEC seconds it:
    1. Scans for stalled runs (no heartbeat for > STALL_TIMEOUT_SEC)
    2. Re-queues stalled runs that are still within retry budget
    3. Re-files failed runs that are eligible for auto-retry
    4. Emits P1 alerts to the activity feed
    """

    def __init__(self) -> None:
        self._state = SupervisorState()
        self._task: asyncio.Task | None = None
        self._stall_count: dict[str, int] = {}  # run_id → consecutive stall detections

    async def start(self) -> None:
        if self._state.running:
            return
        self._state.running = True
        self._task = asyncio.create_task(self._loop())
        log.info("OrchestratorSupervisor: started (interval=%ds stall=%ds)", _SUPERVISOR_INTERVAL_SEC, _STALL_TIMEOUT_SEC)

    async def stop(self) -> None:
        self._state.running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        log.info("OrchestratorSupervisor: stopped (ticks=%d stalled=%d retried=%d alerts=%d)",
                 self._state.ticks, self._state.stalled_recovered, self._state.failed_retried, self._state.alerts_emitted)

    @property
    def state(self) -> SupervisorState:
        return self._state

    async def _loop(self) -> None:
        while self._state.running:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("OrchestratorSupervisor: tick failed")
            await asyncio.sleep(_SUPERVISOR_INTERVAL_SEC)

    async def _tick(self) -> None:
        self._state.ticks += 1
        self._state.last_tick = time.time()

        orchestrator = self._get_orchestrator()
        if orchestrator is None:
            return

        runs = list(orchestrator._runs.values()) if hasattr(orchestrator, '_runs') else []
        now = time.time()

        for run in runs:
            if run.status in ("done", "failed", "cancelled"):
                continue
            if run.status == "awaiting_approval" and not getattr(run, "approved", False):
                self._stall_count.pop(run.run_id, None)  # parked by design: a retry would skip the gate
                continue

            # Check heartbeat staleness
            heartbeat = getattr(run, "last_heartbeat", None)
            if heartbeat is None:
                heartbeat = self._parse_time(run.started_at)

            if heartbeat and now - heartbeat > _STALL_TIMEOUT_SEC:
                await self._handle_stalled(run, orchestrator)
            else:
                self._stall_count.pop(run.run_id, None)

    async def _handle_stalled(self, run: Any, orchestrator: Any) -> None:
        run_id = run.run_id
        self._stall_count[run_id] = self._stall_count.get(run_id, 0) + 1

        # Only act on the 2nd consecutive detection (debounce)
        if self._stall_count[run_id] < 2:
            return

        # A run without its persisted request can never be resumed —
        # execute() needs req.user_id/req.company_id/etc. Fail it now instead
        # of enqueuing execute(None, ...), which raises AttributeError and
        # floods the activity feed with "Future exception was never
        # retrieved" + "OrchestratorQueue ... failed" alert pairs.
        if getattr(run, "_request", None) is None:
            run.status = "failed"
            run.error = (run.error or "") + " | Stalled with no persisted request — cannot resume"
            log.error(
                "OrchestratorSupervisor: run_id=%s stalled with no _request — marked failed", run_id,
            )
            await self._fail_stalled(
                run, orchestrator,
                f"P1: Run {run_id} failed — stalled with no persisted request (cannot resume)")
            return

        # Check retry budget
        retry_count = getattr(run, "retry_count", 0)
        if retry_count >= _MAX_RETRIES:
            run.status = "failed"
            run.error = (run.error or "") + f" | Stalled >{_STALL_TIMEOUT_SEC}s after {retry_count} retries"
            log.error("OrchestratorSupervisor: run_id=%s exceeded retry budget — marked failed", run_id)
            await self._fail_stalled(
                run, orchestrator,
                f"P1: Run {run_id} failed after {retry_count} retries (stalled >{_STALL_TIMEOUT_SEC}s)")
            return

        await self._requeue_stalled(run, orchestrator, retry_count)

    async def _fail_stalled(self, run: Any, orchestrator: Any, message: str) -> None:
        """Persist a stalled run's failure, alert, and forget its stall counter.

        The checkpoint must say "failed" too: one left "running" is revived by
        ``restore_in_flight()`` at every restart and raises the same P1 again.
        """
        run_id = run.run_id
        try:
            await orchestrator._checkpoint(run)
        except Exception:
            log.warning("OrchestratorSupervisor: could not checkpoint failed run %s", run_id, exc_info=True)
        await self._emit_alert(message, run_id=run_id, severity="p1")
        self._state.alerts_emitted += 1
        self._stall_count.pop(run_id, None)

    async def _requeue_stalled(self, run: Any, orchestrator: Any, retry_count: int) -> None:
        """Re-queue the run -- actually enqueue it via the FIFO queue."""
        run_id = run.run_id
        self._stall_count.pop(run_id, None)
        queued = False
        try:
            from services.orchestrator_queue import get_orchestrator_queue
            queue = get_orchestrator_queue()
            # A hung but cancellable task is stopped and released so the retry runs alone;
            # one that ignores cancellation must not get a second copy.
            if queue.is_active(run_id) and not await queue.cancel_active(run_id):
                if not await queue.abandon_active(run_id, "stalled_not_cancellable"):
                    log.error("OrchestratorSupervisor: run_id=%s hung; store did not agree to fail it", run_id)
                    return
                run.status = "failed"
                revoke_attempt(run)  # the stuck handler must not publish its late outcome over this
                run.error = (run.error or "") + " | Stalled and could not be cancelled — not restarted"
                log.error("OrchestratorSupervisor: run_id=%s hung and not cancellable — marked failed", run_id)
                await self._fail_stalled(run, orchestrator,
                                         f"P1: Run {run_id} failed — hung and could not be cancelled")
                return
            queued = await queue.enqueue(
                run_id,
                execute_workflow_job,
                orchestrator.execute,
                run._request,
                resume_run_id=run_id,
                durable_job=workflow_execute_job(run._request),
            ) is not False
        except Exception as exc:
            log.error("Supervisor: failed to enqueue stalled run %s: %s", run_id, exc)
        if not queued:  # a refused attempt does not use up a retry
            log.warning("OrchestratorSupervisor: run_id=%s not re-queued: the queue refused it (already "
                        "queued, running or done, or the run store is unavailable); will retry", run_id)
            return
        run.retry_count = retry_count + 1
        run.status = "queued"
        run.error = (run.error or "") + f" | Auto-requeued after stall (retry {run.retry_count}/{_MAX_RETRIES})"
        log.warning(
            "OrchestratorSupervisor: run_id=%s stalled for >%ds -- re-queued (retry %d/%d)",
            run_id, _STALL_TIMEOUT_SEC, run.retry_count, _MAX_RETRIES,
        )
        self._state.stalled_recovered += 1
        await self._emit_alert(
            f"P1: Run {run_id} stalled — auto-requeued (retry {run.retry_count}/{_MAX_RETRIES})",
            run_id=run_id,
            severity="p1",
        )
        self._state.alerts_emitted += 1

    async def _emit_alert(self, message: str, *, run_id: str, severity: str = "p1") -> None:
        """Emit an alert to the activity feed and log."""
        log.warning("ALERT [%s]: %s", severity, message)
        try:
            # Import inline to avoid circular deps
            from backend.server import log_activity
            await log_activity("supervisor", message, meta={"run_id": run_id, "severity": severity})
        except Exception:
            log.debug("Could not emit activity-feed alert (non-fatal)")

    @staticmethod
    def _get_orchestrator():
        try:
            from services.workflow_orchestrator import get_workflow_orchestrator
            return get_workflow_orchestrator()
        except Exception:
            return None

    @staticmethod
    def _parse_time(ts: str | None) -> float | None:
        if not ts:
            return None
        try:
            import calendar
            from datetime import datetime, timezone
            # RFC 3339
            ts_clean = ts.replace("Z", "+00:00")
            dt = datetime.fromisoformat(ts_clean)
            return dt.timestamp()
        except Exception:
            try:
                return time.mktime(time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ"))
            except Exception:
                return None


# ── Singleton ─────────────────────────────────────────────────────────────────

_supervisor: OrchestratorSupervisor | None = None


def get_orchestrator_supervisor() -> OrchestratorSupervisor:
    global _supervisor
    if _supervisor is None:
        _supervisor = OrchestratorSupervisor()
    return _supervisor


async def start_orchestrator_supervisor() -> None:
    await get_orchestrator_supervisor().start()


async def stop_orchestrator_supervisor() -> None:
    if _supervisor is not None:
        await _supervisor.stop()
