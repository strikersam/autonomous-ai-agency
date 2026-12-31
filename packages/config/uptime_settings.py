"""Uptime settings, read at call time so a dashboard change applies at once.

* ``WATCHDOG_ENABLED`` (on): the watchdog on Cloudflare may start or restart the app.
* ``MEMORY_RESTART_PERCENT`` (90): memory use, as a share of the host's limit, that still
  counts as full after a cleanup and asks for a restart. 0 never asks.
"""
from __future__ import annotations

from packages.config.runs_settings import _flag, _seconds as _int_between


def watchdog_enabled() -> bool:
    """``WATCHDOG_ENABLED``: may the outside watchdog start or restart the app?"""
    return _flag("WATCHDOG_ENABLED", True)


def memory_restart_percent() -> int:
    """``MEMORY_RESTART_PERCENT``: 0 (never) to 99."""
    return _int_between("MEMORY_RESTART_PERCENT", 90, 0, 99)
