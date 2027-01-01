"""tasks/deploy_hold.py — start no new task run while a deploy waits for the running ones.

A deploy replaces this process and cuts off every run in it. ``services/quiet_deploy.py``
therefore holds new runs, waits until the running ones are done, and only then deploys.
``tasks/run_lease.py`` asks here before every claim, so the dispatcher, the heartbeats and
the API all follow it; a refused task simply stays in the queue.

The hold lives in this process and ends by itself: a deploy check that stopped working
must never leave the agency idle.
"""
from __future__ import annotations

import time

_until = 0.0


def hold(seconds: float) -> None:
    """Start no new run for *seconds* from now."""
    global _until
    _until = time.monotonic() + seconds


def release() -> None:
    """Let new runs start again."""
    global _until
    _until = 0.0


def active() -> bool:
    """True while new runs have to wait."""
    return time.monotonic() < _until


def running() -> set[str]:
    """Ids of the tasks that this process is running."""
    from packages.runs.task_binding import active_bindings
    from tasks.run_lease import claimed_here

    return claimed_here() | {binding.task_id for binding in active_bindings()}
