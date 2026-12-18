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
import uuid
from types import CodeType
from typing import Any

log = logging.getLogger("qwen-proxy")

_IDENTITIES: dict[str, str] = {}


def _const(value: Any) -> str:
    """A process-independent rendering of one code constant (nested code included)."""
    if isinstance(value, CodeType):
        return _code_fingerprint(value)
    if isinstance(value, (frozenset, set)):  # repr order follows the hash seed
        return "{" + ",".join(sorted(_const(v) for v in value)) + "}"
    if isinstance(value, tuple):
        return "(" + ",".join(_const(v) for v in value) + ")"
    return f"{type(value).__name__}:{value!r}"


def _code_fingerprint(code: CodeType) -> str:
    """Bytecode, names and every constant (literals and nested functions) of *code*."""
    return "|".join((code.co_code.hex(), ",".join(code.co_names),
                     "[" + ",".join(_const(c) for c in code.co_consts) + "]"))


def _source_of(factory: Any) -> str:
    """The defining module's source; failing that, a fingerprint of the factory's code.

    The fingerprint covers constants and nested code too, so two versions that differ
    only in a literal (bytecode alone would match) get different identities. A factory
    with neither (no source, no code object) gets an identity of this process only, so
    no approval given elsewhere can carry over to it.
    """
    try:
        module = inspect.getmodule(factory)
        if module is not None:
            return inspect.getsource(module)
    except (OSError, TypeError):
        log.debug("workflow identity: no source for %r; using its code", factory)
    code = getattr(factory, "__code__", None) or getattr(
        getattr(factory, "__call__", None), "__code__", None)
    if code is None:
        log.warning("workflow identity: %r has no source or code; approvals will not carry "
                    "over between processes", factory)
        return f"unidentified:{uuid.uuid4().hex}"
    # A callable instance has no __qualname__, and its repr holds a memory address that
    # differs per process: name it by its class instead.
    label = getattr(factory, "__qualname__", None) or (
        f"{type(factory).__module__}.{type(factory).__qualname__}")
    return f"{label!r}:{_code_fingerprint(code)}"


def remember(name: str, version: str, factory: Any) -> None:
    """Record the identity of workflow *name* as registered in this process."""
    raw = f"{version}\n{_source_of(factory)}"
    _IDENTITIES[name] = hashlib.sha256(raw.encode("utf-8")).hexdigest()


def identity_of(name: str | None) -> str | None:
    """The registered identity of workflow *name*, or None when it is not registered."""
    return _IDENTITIES.get(name or "")


async def identity_of_run(store: Any, run_id: str) -> str | None:
    """The current identity of the workflow that root *run_id* was submitted for."""
    root = await store.get(run_id)
    return identity_of((getattr(root, "dispatch", None) or {}).get("workflow"))
