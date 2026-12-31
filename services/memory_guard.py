"""services/memory_guard.py — keep RSS from creeping to OOM on small dynos.

The backend runs a lot of threads for an async service — motor, httpx, the
APScheduler thread pool, and every ``asyncio.to_thread`` call — against a
constant churn of short-lived buffers (RSS/feed fetches, JSON payloads, health
probes, Langfuse events). glibc keeps freed memory in per-thread arenas and, by
default, only ever returns the *top* of the main heap to the kernel. Freed
blocks stranded in the middle of an arena stay mapped, so RSS climbs
monotonically even while live-object memory is flat — the sawtooth that
OOM-kills the 512 MB free instance (observed: ~450 MB baseline creeping ~10 MB
every 10 min to ~510 MB, then a restart).

This loop periodically runs a ``gc.collect()`` and then a glibc
``malloc_trim(0)``, which walks every arena and hands fully-free pages back to
the OS — the piece the automatic top-of-heap trimming misses. It pairs with
``MALLOC_ARENA_MAX`` (set in the Dockerfile / render.yaml), which caps how many
arenas exist in the first place.

Everything here is best-effort and fail-soft: on a libc without
``malloc_trim`` (e.g. musl/Alpine) the trim is skipped and the gc sweep still
runs. The loop never raises out — a memory guard that crashes the process it is
meant to protect would be worse than none.
"""
from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import gc
import logging
import os
from pathlib import Path
from typing import Callable

from packages.config.uptime_settings import memory_restart_percent

log = logging.getLogger("qwen-proxy")

# Never sweep faster than this, whatever the env says — a 0 or negative value
# would turn the loop into a CPU-burning busy-wait, which on a box we are trying
# to *relieve* is strictly worse than the leak.
_MIN_INTERVAL_SEC = 30

# Full after this many sweeps in a row means cleaning does not help.
_FULL_SWEEPS = 2
_CGROUP = Path("/sys/fs/cgroup")
_full_sweeps = 0


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):  # missing file, or "max" for no limit
        return None


def memory_percent() -> float | None:
    """Memory the container uses, as a share of its limit. None without a known limit.

    Counts the whole container, because the host stops it for its total: agents start
    git, test and coding processes of their own. File cache is left out: the kernel drops it
    before it runs out of memory, and a restart would not free more.
    """
    limit, used = _read_int(_CGROUP / "memory.max"), _read_int(_CGROUP / "memory.current")
    stat, cache_keys = _CGROUP / "memory.stat", ("inactive_file", "active_file")
    if used is None:  # cgroup v1
        base = _CGROUP / "memory"
        limit, used = _read_int(base / "memory.limit_in_bytes"), _read_int(base / "memory.usage_in_bytes")
        stat, cache_keys = base / "memory.stat", ("total_inactive_file", "total_active_file")
    if not limit or used is None or limit >= 1 << 60:  # v1 writes a huge number for "no limit"
        return None
    try:
        cache = sum(int(v) for k, v in (line.split() for line in stat.read_text().splitlines())
                    if k in cache_keys)
    except (OSError, ValueError):
        cache = 0
    return 100.0 * max(0, used - cache) / limit


def note_sweep() -> bool:
    """Record whether memory is still full after a sweep. True while it is."""
    global _full_sweeps
    threshold, percent = memory_restart_percent(), memory_percent()
    full = bool(threshold) and percent is not None and percent >= threshold
    _full_sweeps = _full_sweeps + 1 if full else 0
    if full:
        log.warning("memory_guard: %.0f%% of the memory limit in use after a cleanup", percent)
    return full


def restart_wanted() -> bool:
    """True when repeated cleanups left memory full. The watchdog reads it in /api/ping."""
    return bool(memory_restart_percent()) and _full_sweeps >= _FULL_SWEEPS


def _resolve_interval_sec() -> int:
    """Parse the sweep interval, flooring it and tolerating a bad value.

    180s is frequent enough to flatten the sawtooth well below the OOM ceiling
    without measurable CPU (a trim is microseconds). A non-integer or too-small
    value falls back / floors to a safe minimum rather than busy-looping.
    """
    raw = os.environ.get("MEMORY_GUARD_INTERVAL_SEC", "180")
    try:
        val = int(raw)
    except (TypeError, ValueError):
        log.warning("memory_guard: invalid MEMORY_GUARD_INTERVAL_SEC=%r; using 180", raw)
        val = 180
    return max(_MIN_INTERVAL_SEC, val)


_INTERVAL_SEC = _resolve_interval_sec()


def memory_guard_enabled() -> bool:
    """True unless explicitly disabled. Default on: the whole point is that the
    constrained deployment does not have to remember to turn it on."""
    return os.environ.get("MEMORY_GUARD_ENABLED", "true").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _load_malloc_trim() -> "Callable[[int], int] | None":
    """Resolve glibc ``malloc_trim``. Returns None when unavailable (non-glibc)."""
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
        trim = libc.malloc_trim
        trim.argtypes = [ctypes.c_size_t]
        trim.restype = ctypes.c_int
        return trim
    except Exception:  # noqa: BLE001 - any failure means "no trim available"
        return None


def trim_now(trim: "Callable[[int], int] | None" = None) -> int:
    """Run one gc sweep + malloc_trim. Returns objects collected. Never raises."""
    collected = 0
    try:
        collected = gc.collect()
        _trim = trim if trim is not None else _load_malloc_trim()
        if _trim is not None:
            _trim(0)
    except Exception as exc:  # noqa: BLE001 - protective, must not propagate
        log.debug("memory_guard: trim failed (ignored): %s", exc)
    return collected


async def memory_guard_loop() -> None:
    """Sweep + trim on a fixed interval until cancelled."""
    trim = _load_malloc_trim()
    # Re-clamp at loop entry so even a directly-mutated module global (or a test
    # that sets _INTERVAL_SEC) can never produce a busy-wait.
    interval = max(_MIN_INTERVAL_SEC, _INTERVAL_SEC)
    log.info(
        "Memory guard started — gc + malloc_trim every %ds (malloc_trim=%s)",
        interval, "available" if trim else "unavailable",
    )
    full = False
    while True:
        try:
            await asyncio.sleep(_MIN_INTERVAL_SEC if full else interval)
            # malloc_trim took 8 s on the loop (2026-11-15 stall); ctypes releases the GIL.
            await asyncio.to_thread(trim_now, trim)
            full = await asyncio.to_thread(note_sweep)
        except asyncio.CancelledError:
            log.info("Memory guard stopped")
            raise
        except Exception as exc:  # noqa: BLE001 - the loop must outlive its errors
            log.debug("memory_guard tick failed (ignored): %s", exc)
