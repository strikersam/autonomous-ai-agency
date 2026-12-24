"""Where task work may run, read at call time so a dashboard change applies at once.

``TASKS_ONLY_IN_SANDBOX`` (on): once a sandbox server such as Hoody is set up, a task
never runs its commands on the app's own server. A task whose sandbox cannot open, or is
lost, waits and goes on from its last finished step.
"""
from __future__ import annotations

from packages.config.runs_settings import _flag


def tasks_only_in_sandbox() -> bool:
    """``TASKS_ONLY_IN_SANDBOX``: wait for a sandbox instead of using the app's server."""
    return _flag("TASKS_ONLY_IN_SANDBOX", True)
