"""Settings for asking the host again after a dropped deploy, read at call time.

* ``AGENCY_DEPLOY_HOOK_SECRET_URL`` (unset): the host's deploy hook. Its URL is the credential,
  so it is environment-only, never logged and never a dashboard control.
* ``DEPLOY_CATCHUP_ENABLED`` (on): call that hook when master's newest commit does not
  arrive. Does nothing without the hook.
"""
from __future__ import annotations

import os

from packages.config.runs_settings import _FALSEY, _flag


def deploy_catchup_enabled() -> bool:
    """``DEPLOY_CATCHUP_ENABLED``: ask the host again after a dropped deploy."""
    return _flag("DEPLOY_CATCHUP_ENABLED", True)


def is_on(saved: str | None) -> bool:
    """A saved dashboard value of the switch; without one the environment decides."""
    if saved is None:
        return deploy_catchup_enabled()
    return saved.strip().lower() not in _FALSEY


def deploy_hook_url() -> str:
    """``AGENCY_DEPLOY_HOOK_SECRET_URL`` when it is an https address, else empty. A secret."""
    url = os.environ.get("AGENCY_DEPLOY_HOOK_SECRET_URL", "").strip()
    return url if url.startswith("https://") else ""
