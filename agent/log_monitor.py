"""agent/log_monitor.py — Application Log Monitor

Captures ERROR/CRITICAL log records emitted by the running proxy and turns
them into self-healing fix tasks.  Works by attaching a custom
``logging.Handler`` to the root logger at startup.

Rate-limiting:
  - At most one task per unique error signature per hour.
  - Signature = sha256(logger_name + message[:120]).
  - A separate IGNORED_LOGGERS set suppresses noisy, non-actionable loggers.

Usage (called once at startup in proxy.py)::

    monitor = LogMonitor()
    monitor.attach()

The monitor is also a singleton so any module can call
``get_log_monitor()`` to retrieve it.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import time
import threading
from typing import Any

log = logging.getLogger("qwen-proxy")

# Loggers that emit errors we don't want to auto-fix (too noisy or not actionable).
IGNORED_LOGGERS: frozenset[str] = frozenset(
    {
        "uvicorn.error",
        "uvicorn.access",
        "httpx",
        "httpcore",
        "asyncio",
        "multipart",
        # python-engineio inside the Daytona/E2B SDKs logs its own keep-alive
        # timeout ("packet queue is empty, aborting"). It is a dropped sandbox
        # connection, not a bug in this repo; the sandbox chain already falls back.
        "engineio.client",
        "engineio.server",
        "qwen-proxy",        # avoid self-feeding: our own logger errors are already tracked
    }
)

# Don't create a task for the same error within this window.
COOLDOWN_SECONDS: int = 3600  # 1 hour

# Global safety cap: max auto-created fix tasks per rolling hour. A system that
# is *already* erroring (e.g. a slow free brain timing out) must not trigger a
# self-heal task storm that saturates the dispatcher and makes everything slower
# — the exact "timeout → fix task → slow run → timeout → …" amplification. Set
# to 0 to disable the cap.
MAX_TASKS_PER_HOUR: int = int(os.environ.get("LOG_MONITOR_MAX_TASKS_PER_HOUR", "6"))

# Substrings that mark OPERATIONAL / transient failures (infra, not code bugs).
# Auto-creating a fix task for these is noise and the main storm vector, so they
# are skipped regardless of which logger emitted them. Matched case-insensitively.
_OPERATIONAL_PATTERNS: tuple[str, ...] = (
    "timed out", "timeout", "blocked after", "all runtimes failed",
    "dispatch attempt", "runtimeunavailable", "unavailable:", "no module named",
    "rate limit", "ratelimit", "429", "502", "503", "504",
    "connection refused", "econnrefused", "connection error", "connection reset",
    "read timeout", "temporarily unavailable", "policy prevents paid escalation",
    "service unavailable", "bad gateway", "gateway timeout",
)

# An agency task's own failure, reported by the runtime that ran it. The task
# system already owns that outcome (rework, then FAILED, then the reconciler),
# so it is neither a code bug nor an incident: counting it filed "task failed"
# incidents whose fix tasks failed in turn, a loop that ran all day on
# 2026-10-15 and sent agents hunting for a hermes_server package that does not
# exist. Matched case-insensitively against the first line only: a traceback
# below it can carry a real bug's exception, which must still be seen.
_TASK_OUTCOME_PATTERNS: tuple[str, ...] = ("hermes_server: task ",)


class _ErrorCaptureHandler(logging.Handler):
    """Logging handler that forwards ERROR/CRITICAL records to LogMonitor."""

    def __init__(self, monitor: "LogMonitor") -> None:
        super().__init__(level=logging.ERROR)
        self._monitor = monitor

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
            self._monitor._on_log_error(record.name, record.levelname, message)
        except Exception:
            pass  # never let the logging handler raise


class LogMonitor:
    """Attach to the root logger and forward errors to the self-healing agent.

    Usage::

        monitor = LogMonitor()
        monitor.attach()
    """

    def __init__(self) -> None:
        self._handler: _ErrorCaptureHandler | None = None
        self._cooldowns: dict[str, float] = {}  # sig → last_task_time
        self._lock = threading.Lock()
        self._task_count = 0
        self._created_times: list[float] = []  # monotonic ts of recent auto-tasks
        self._cap_warned = False

    # ── Public API ────────────────────────────────────────────────────────────

    def attach(self) -> None:
        """Register the error capture handler on the root logger."""
        if self._handler is not None:
            return
        self._handler = _ErrorCaptureHandler(self)
        formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        self._handler.setFormatter(formatter)
        logging.getLogger().addHandler(self._handler)
        log.info("LogMonitor attached — backend errors will auto-create fix tasks")

    def detach(self) -> None:
        if self._handler:
            logging.getLogger().removeHandler(self._handler)
            self._handler = None

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "attached": self._handler is not None,
                "tasks_created": self._task_count,
                "active_cooldowns": len(self._cooldowns),
            }

    # ── Internal ──────────────────────────────────────────────────────────────

    def _on_log_error(self, logger_name: str, level: str, message: str) -> None:
        if logger_name in IGNORED_LOGGERS:
            return
        if "LogMonitor" in (message or ""):
            return
        # Operational / transient infra errors are not auto-fixable code bugs and
        # are the main self-heal storm vector, so they still create no fix task
        # here. But dropping them outright left them with no path at all: a
        # failure recurring every few minutes for hours produced zero signal
        # inside the platform, and the only way anyone learned of it was a human
        # reading the dashboard. They are now counted instead — and once one
        # recurs past the tracker's threshold it is diagnosed (Render logs, plus
        # the phase markers that name the stalled call) and filed **once**
        # through the existing ImprovementLoop intake. See
        # agent/operational_incidents.py for the threshold/cooldown/cap bounds
        # that keep this from becoming the storm this branch guards against.
        msg_l = (message or "").lower()
        first_line = msg_l.split("\n", 1)[0]
        if any(p in first_line for p in _TASK_OUTCOME_PATTERNS):
            return
        if any(p in msg_l for p in _OPERATIONAL_PATTERNS):
            _record_operational(logger_name, message)
            return
        sig = _sig(logger_name, message)
        now = time.monotonic()
        # _NEVER_SEEN sentinel is negative so that `now - sentinel` is always > COOLDOWN,
        # meaning the very first occurrence of an error is never blocked.
        _NEVER_SEEN = -(COOLDOWN_SECONDS + 1)

        # Closed-loop self-heal (G2): report EVERY recurrence to the healer
        # (even within the task-creation cooldown) so a heal that is verifying a
        # fix can detect that the error came back and regress/retry. Best-effort.
        _note_recurrence(sig)

        with self._lock:
            last = self._cooldowns.get(sig, _NEVER_SEEN)
            if now - last < COOLDOWN_SECONDS:
                return
            # Global hourly cap — prevent a self-heal task storm from saturating
            # the dispatcher when many distinct errors fire in a short window.
            if MAX_TASKS_PER_HOUR > 0:
                cutoff = now - 3600.0
                self._created_times = [t for t in self._created_times if t >= cutoff]
                if len(self._created_times) >= MAX_TASKS_PER_HOUR:
                    if not self._cap_warned:
                        log.warning(
                            "LogMonitor: hourly fix-task cap (%d) reached — "
                            "suppressing further auto-heal tasks this hour.",
                            MAX_TASKS_PER_HOUR,
                        )
                        self._cap_warned = True
                    return
                self._created_times.append(now)
                self._cap_warned = False
            self._cooldowns[sig] = now
            self._task_count += 1

        title = f"Backend {level}: {logger_name} — {_strip_prefix(message)[:80]}"
        description = (
            f"The server emitted a `{level}` log entry from `{logger_name}`.\n\n"
            f"**Full message:**\n```\n{message[:2000]}\n```\n\n"
            "Please investigate the root cause and apply the minimum fix."
        )
        # Run async dispatch from sync logging handler via thread-safe scheduling.
        # Pass the signature so recurrences map back to this exact heal (G2).
        _dispatch_async(title, description, sig)
        log.debug("LogMonitor: created fix task for %s (sig=%s)", logger_name, sig[:8])


# The handler's formatter prefixes every line with "<asctime> [<LEVEL>] ". Left in,
# that timestamp (to the millisecond) made every occurrence of the same error a new
# signature, so neither the cooldown nor the healer's dedup ever matched and one
# recurring line filed a fix task each time (211 "fix" schedules on 2026-11-14).
_LINE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[,.]\d+)?\s+\[\w+\]\s+")


def _strip_prefix(message: str) -> str:
    """The message without the formatter's timestamp and level prefix."""
    return _LINE_PREFIX.sub("", message or "", count=1)


def _sig(logger_name: str, message: str) -> str:
    raw = f"{logger_name}:{_strip_prefix(message)[:120]}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _record_operational(logger_name: str, message: str) -> None:
    """Best-effort: hand an operational failure to the incident tracker.

    Import is local and the whole call is guarded because this runs inside a
    ``logging.Handler`` — a failure here must never propagate into the emit
    path that every other log line in the process shares.
    """
    try:
        from agent.improvement_loop import get_improvement_loop
        from agent.operational_incidents import record_operational_error, signature_for

        record_operational_error(logger_name, message)
        loop = get_improvement_loop()
        if loop:  # every occurrence, also those too rare to be reported as an incident again
            loop.note_seen(f"ops-{signature_for(logger_name, message)}")
    except Exception as exc:  # noqa: BLE001 - incident tracking is best-effort
        # An ImportError here disables incident tracking for the whole process
        # life, which is exactly the kind of silent degradation that let this
        # class of failure go unnoticed in the first place.
        log.debug("LogMonitor: operational incident tracking unavailable: %s", exc)


def _note_recurrence(sig: str) -> None:
    """Best-effort, synchronous: tell the healer this signature was seen again."""
    from agent.self_healing import get_self_healing_agent

    healer = get_self_healing_agent()
    if not healer:
        return
    try:
        healer.note_recurrence(sig)
    except Exception:  # nosec B110 - recurrence notification is best-effort
        pass


def _dispatch_async(title: str, description: str, signature: str | None = None) -> None:
    """Fire-and-forget: schedule a self-healing task from any thread."""
    from agent.self_healing import get_self_healing_agent

    healer = get_self_healing_agent()
    if not healer:
        return

    async def _run():
        await healer.on_manual_report(title, description, severity="medium", signature=signature)

    # If there's a running event loop (typical in uvicorn), schedule there.
    # Otherwise use asyncio.run() in a fresh thread.
    try:
        loop = asyncio.get_running_loop()
        loop.call_soon_threadsafe(lambda: loop.create_task(_run()))
    except RuntimeError:
        threading.Thread(target=asyncio.run, args=(_run(),), daemon=True).start()


# ── Singleton ─────────────────────────────────────────────────────────────────

_monitor_instance: LogMonitor | None = None


def set_log_monitor(instance: LogMonitor) -> None:
    global _monitor_instance
    _monitor_instance = instance


def get_log_monitor() -> LogMonitor | None:
    return _monitor_instance
