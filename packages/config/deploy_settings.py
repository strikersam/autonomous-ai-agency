"""Settings for asking the host again after a dropped deploy, read at call time.

* ``AGENCY_DEPLOY_HOOK_SECRET_URL`` (unset): the host's deploy hook. Its URL is the credential,
  so it is environment-only, never logged and never a dashboard control.
* ``DEPLOY_CATCHUP_ENABLED`` (on): call that hook when master's newest commit does not
  arrive. Does nothing without the hook.
* ``DEPLOY_WAIT_FOR_TASKS`` (off): this build asks for every merge itself, once no task runs.
  Needs the hook, and the host set not to deploy pushes by itself.
* ``DEPLOY_MAX_WAIT_MINUTES`` (60): deploy after this long even if tasks still run.
* ``WORKER_FINISH_MINUTES`` (0): how long a stopping worker waits for its running tasks. The
  host must allow at least as long before it kills the process (``stop_grace_period``).
"""
from __future__ import annotations

import os

from packages.config.runs_settings import _FALSEY, _TRUTHY, _flag, _seconds as _int_between


def deploy_catchup_enabled() -> bool:
    """``DEPLOY_CATCHUP_ENABLED``: ask the host again after a dropped deploy."""
    return _flag("DEPLOY_CATCHUP_ENABLED", True)


def is_on(saved: str | None) -> bool:
    """A saved dashboard value of the switch; without one the environment decides."""
    if saved is None:
        return deploy_catchup_enabled()
    return saved.strip().lower() not in _FALSEY


def waits_for_tasks(saved: str | None = None) -> bool:
    """``DEPLOY_WAIT_FOR_TASKS``; a saved dashboard value decides before the environment."""
    if saved is None:
        return _flag("DEPLOY_WAIT_FOR_TASKS", False)
    return saved.strip().lower() in _TRUTHY


def deploy_max_wait_minutes() -> int:
    """``DEPLOY_MAX_WAIT_MINUTES``: 1 to 720."""
    return _int_between("DEPLOY_MAX_WAIT_MINUTES", 60, 1, 720)


def worker_finish_minutes() -> int:
    """``WORKER_FINISH_MINUTES``: 0 (stop at once) to 720."""
    return _int_between("WORKER_FINISH_MINUTES", 0, 0, 720)


def deploys_when_quiet() -> bool:
    """True when this build replaces itself, so nobody else should ask for a deploy."""
    return waits_for_tasks() and bool(deploy_hook_url())


def deploy_hook_url() -> str:
    """``AGENCY_DEPLOY_HOOK_SECRET_URL`` when it is an https address, else empty. A secret."""
    url = os.environ.get("AGENCY_DEPLOY_HOOK_SECRET_URL", "").strip()
    return url if url.startswith("https://") else ""
