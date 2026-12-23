"""Disk protection settings, read at call time so a dashboard change applies at once.

* ``DISK_GUARD_ENABLED`` (on): clean leftover task folders regularly and refuse a new
  task copy while the disk is nearly full.
* ``DISK_GUARD_INTERVAL_SEC`` (600): seconds between two cleanups.
* ``TASK_DISK_BUDGET_MB`` (5120): the most all task folders together may use.
* ``APP_DISK_LIMIT_MB`` (0): the hosting plan's disk size. 0 is automatic: 15 GB on
  Altare, no limit elsewhere.
"""
from __future__ import annotations

from packages.config.runs_settings import _flag, _seconds as _int_between


def disk_guard_enabled() -> bool:
    """``DISK_GUARD_ENABLED``: regular cleanup and the check before a task starts."""
    return _flag("DISK_GUARD_ENABLED", True)


def disk_guard_interval_s() -> int:
    """``DISK_GUARD_INTERVAL_SEC``: seconds between cleanups, 60 to 86400."""
    return _int_between("DISK_GUARD_INTERVAL_SEC", 600, 60, 86400)


def task_disk_budget_mb() -> int:
    """``TASK_DISK_BUDGET_MB``: the most all task folders together may use."""
    return _int_between("TASK_DISK_BUDGET_MB", 5120, 256, 1024 * 1024)


def app_disk_limit_mb() -> int:
    """``APP_DISK_LIMIT_MB``: size of the hosting plan's disk; 0 is automatic."""
    return _int_between("APP_DISK_LIMIT_MB", 0, 0, 100 * 1024 * 1024)
