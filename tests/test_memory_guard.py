"""tests/test_memory_guard.py — the RSS guard must be safe and total.

The guard exists to protect a memory-constrained process, so its own failure
modes matter more than its happy path: it must never raise, must degrade when
``malloc_trim`` is unavailable (non-glibc), and must honour its enable flag.
"""
from __future__ import annotations

import asyncio

import pytest

from services import memory_guard


def test_enabled_by_default(monkeypatch):
    monkeypatch.delenv("MEMORY_GUARD_ENABLED", raising=False)
    assert memory_guard.memory_guard_enabled() is True


@pytest.mark.parametrize("value,expected", [
    ("false", False), ("0", False), ("no", False), ("off", False),
    ("true", True), ("1", True), ("yes", True),
])
def test_enable_flag_parsing(monkeypatch, value, expected):
    monkeypatch.setenv("MEMORY_GUARD_ENABLED", value)
    assert memory_guard.memory_guard_enabled() is expected


def test_trim_now_returns_int_and_never_raises():
    # On glibc this actually trims; elsewhere it just does the gc sweep. Either
    # way it must return an int and not raise.
    result = memory_guard.trim_now()
    assert isinstance(result, int)


def test_trim_now_survives_a_broken_trim():
    # A malloc_trim that raises must be swallowed, not propagated.
    def _boom(_n: int) -> int:
        raise RuntimeError("simulated libc failure")

    assert memory_guard.trim_now(trim=_boom) >= 0


@pytest.mark.parametrize("raw,expected_floor", [
    ("0", True), ("-5", True), ("1", True), ("10", True),  # too-small → floored
    ("not-an-int", True), ("", True),                       # invalid → default then floored
])
def test_interval_is_floored_never_busy_loops(monkeypatch, raw, expected_floor):
    # A 0/negative/invalid interval must never yield a sub-minimum sleep, which
    # would turn the guard into a CPU-burning busy-wait.
    monkeypatch.setenv("MEMORY_GUARD_INTERVAL_SEC", raw)
    assert memory_guard._resolve_interval_sec() >= memory_guard._MIN_INTERVAL_SEC


def test_interval_honours_a_valid_large_value(monkeypatch):
    monkeypatch.setenv("MEMORY_GUARD_INTERVAL_SEC", "600")
    assert memory_guard._resolve_interval_sec() == 600


def test_load_malloc_trim_is_callable_or_none():
    trim = memory_guard._load_malloc_trim()
    assert trim is None or callable(trim)


@pytest.mark.asyncio
async def test_loop_cancels_cleanly(monkeypatch):
    # Make the interval tiny so the loop parks on sleep immediately, then cancel.
    monkeypatch.setattr(memory_guard, "_INTERVAL_SEC", 0)
    task = asyncio.create_task(memory_guard.memory_guard_loop())
    await asyncio.sleep(0)  # let it start and hit the first await
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_the_trim_runs_off_the_event_loop(monkeypatch):
    """2026-11-15: malloc_trim ran on the loop and stalled it for 8 s."""
    import threading
    import time

    monkeypatch.setattr(memory_guard, "_INTERVAL_SEC", 0)
    monkeypatch.setattr(memory_guard, "_MIN_INTERVAL_SEC", 0.01)
    seen: dict[str, object] = {}

    def slow_trim(_trim=None):
        seen["thread"] = threading.current_thread()
        time.sleep(0.5)
        return 0

    monkeypatch.setattr(memory_guard, "trim_now", slow_trim)
    task = asyncio.create_task(memory_guard.memory_guard_loop())
    gaps, last = [], time.monotonic()
    deadline = last + 0.9
    while time.monotonic() < deadline:
        await asyncio.sleep(0.01)
        now = time.monotonic()
        gaps.append(now - last)
        last = now
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert seen.get("thread") is not threading.main_thread(), "trim ran on the loop thread"
    assert max(gaps) < 0.25, f"the loop was blocked for {max(gaps):.2f}s"


def _cgroup(tmp_path, monkeypatch, used: int, limit: str, cache: int = 0):
    (tmp_path / "memory.current").write_text(f"{used}\n")
    (tmp_path / "memory.max").write_text(f"{limit}\n")
    (tmp_path / "memory.stat").write_text(f"anon 1\ninactive_file {cache // 5}\nactive_file {cache - cache // 5}\n")
    monkeypatch.setattr(memory_guard, "_CGROUP", tmp_path)
    monkeypatch.setattr(memory_guard, "_full_sweeps", 0)


def test_memory_that_stays_full_asks_for_a_restart(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMORY_RESTART_PERCENT", raising=False)
    _cgroup(tmp_path, monkeypatch, 950, "1000")
    assert memory_guard.note_sweep() is True
    assert memory_guard.restart_wanted() is False, "one full sweep is not enough"
    memory_guard.note_sweep()
    assert memory_guard.restart_wanted() is True
    (tmp_path / "memory.current").write_text("300\n")
    memory_guard.note_sweep()
    assert memory_guard.restart_wanted() is False


@pytest.mark.parametrize("used,limit,cache,expected", [
    (950, "1000", 500, 45.0),   # file cache, most of it in active use, is not a reason to restart
    (950, "max", 0, None),      # no limit: nothing to protect
])
def test_memory_percent(tmp_path, monkeypatch, used, limit, cache, expected):
    _cgroup(tmp_path, monkeypatch, used, limit, cache)
    assert memory_guard.memory_percent() == expected


def test_memory_percent_reads_cgroup_v1(tmp_path, monkeypatch):
    base = tmp_path / "memory"
    base.mkdir()
    (base / "memory.usage_in_bytes").write_text("900")
    (base / "memory.limit_in_bytes").write_text("1000")
    (base / "memory.stat").write_text("total_inactive_file 40\ntotal_active_file 60\n")
    monkeypatch.setattr(memory_guard, "_CGROUP", tmp_path)
    assert memory_guard.memory_percent() == 80.0
    (base / "memory.limit_in_bytes").write_text("9223372036854771712")
    assert memory_guard.memory_percent() is None


def test_restart_threshold_is_a_live_control(tmp_path, monkeypatch):
    _cgroup(tmp_path, monkeypatch, 950, "1000")
    memory_guard.note_sweep()
    memory_guard.note_sweep()
    monkeypatch.setenv("MEMORY_RESTART_PERCENT", "0")
    assert memory_guard.restart_wanted() is False
