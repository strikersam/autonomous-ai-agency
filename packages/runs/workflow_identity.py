"""packages/runs/workflow_identity.py — what a registered workflow will actually run.

A composition approval is bound to an action digest (``composition_approvals``). That
digest must also change when a deploy changes the workflow behind a parked run, or a
grant given for the old behaviour would let the new behaviour run. The identity is the
registered version plus a hash of the source of the module that defines the factory, so
an edit to that module counts even when nobody bumped the version. A behaviour change
that lives only in another module (a helper it imports) still needs a version bump.
"""
from __future__ import annotations

import hashlib
import inspect
import logging
from typing import Any

log = logging.getLogger("qwen-proxy")

_IDENTITIES: dict[str, str] = {}


def _source_of(factory: Any) -> str:
    """The defining module's source; failing that, the factory's own bytecode."""
    try:
        module = inspect.getmodule(factory)
        if module is not None:
            return inspect.getsource(module)
    except (OSError, TypeError):
        log.debug("workflow identity: no source for %r; using its bytecode", factory)
    code = getattr(factory, "__code__", None)
    return f"{getattr(factory, '__qualname__', factory)!r}:{code.co_code.hex() if code else ''}"


def remember(name: str, version: str, factory: Any) -> None:
    """Record the identity of workflow *name* as registered in this process."""
    raw = f"{version}\n{_source_of(factory)}"
    _IDENTITIES[name] = hashlib.sha256(raw.encode("utf-8")).hexdigest()


def identity_of(name: str | None) -> str | None:
    """The registered identity of workflow *name*, or None when it is not registered."""
    return _IDENTITIES.get(name or "")
