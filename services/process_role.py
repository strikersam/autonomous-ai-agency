"""services/process_role.py — does this process start agency work, or does the worker?

With ``RUN_BACKGROUND_IN_WEB=false`` a separate worker (``worker_main.py``) runs the tasks.
The web process then only serves the dashboard: whatever would start a task, a CEO cycle or
a schedule there leaves it in the shared database for the worker. A deploy of the web
process therefore cuts off no task.

``backend/server.py`` decides this once at startup. Everywhere else (the worker, scripts,
tests) the answer stays "this process does the work".
"""
from __future__ import annotations

_left_to_worker = False


def leave_work_to_worker(on: bool) -> None:
    """Set by the web process at startup, and taken back when it stops."""
    global _left_to_worker
    _left_to_worker = on


def worker_does_the_work() -> bool:
    """True in a web process whose tasks a separate worker runs."""
    return _left_to_worker
