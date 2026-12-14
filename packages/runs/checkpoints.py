"""packages/runs/checkpoints.py — the durable mirror of agent and workflow checkpoints.

``agent/checkpoint.py`` writes numbered JSON files on the local disk, which a
worker on another host (or a fresh container) cannot see. Each new latest
checkpoint is also mirrored here, in the ``run_checkpoints`` collection of the
shared storage backend, one document per session holding the latest and the
previous checkpoint. ``load_latest`` is the fallback when the files are gone.
The durable composition worker (``packages/runs/worker.py``) stores its
workflow checkpoints here too, keyed by run id.

Integrity (schema 2): each stored checkpoint is an envelope
``{"schema": 2, "sha256": <digest of the canonical JSON body>, "body": {...}}``.
``load_latest`` drops an envelope whose digest does not match (a torn or
tampered write) and falls back to the previous checkpoint; it never invents
one. A bare dict written by schema 1 is read as is (migration on read) and
rewritten as an envelope on the next save. ``health`` reports what is usable.

Every function is best effort: it logs and returns rather than raise, so a
storage outage never breaks the agent loop.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any

from packages.runs.backend import DocTable, MemoryTable, table_for

log = logging.getLogger("qwen-proxy")

RUN_CHECKPOINTS = "run_checkpoints"
CHECKPOINT_SCHEMA = 2

_memory: dict[str, MemoryTable] = {}
_table: DocTable | None = None


def _checkpoints() -> DocTable:
    global _table
    if _table is None:
        from packages.runs.store import get_run_store

        _table = table_for(get_run_store()._db, RUN_CHECKPOINTS, _memory)
    return _table


def reset() -> None:
    """Forget the cached table (tests, or after the run store was replaced)."""
    global _table
    _table = None
    _memory.clear()


def _digest(body: dict[str, Any]) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _normalized(body: dict[str, Any]) -> dict[str, Any]:
    """*body* as it reads back from JSON storage (integer keys become strings, etc.)."""
    return json.loads(json.dumps(body, default=str))


def seal(body: dict[str, Any]) -> dict[str, Any]:
    """Wrap *body* in a schema 2 envelope carrying its digest.

    The body is normalized to its JSON form first, and that same form is stored, so
    a store that serializes JSON (SQLite) reads back exactly what was hashed.
    """
    body = _normalized(body)
    return {"schema": CHECKPOINT_SCHEMA, "sha256": _digest(body), "body": body}


def unseal(stored: Any) -> tuple[dict[str, Any] | None, str]:
    """(body, status) of one stored checkpoint; status is ok, legacy, corrupt or missing."""
    if not isinstance(stored, dict):
        return None, "missing" if stored is None else "corrupt"
    if "schema" not in stored:
        return stored, "legacy"  # schema 1: a bare Checkpoint.to_dict()
    body = stored.get("body")
    if (stored.get("schema") != CHECKPOINT_SCHEMA or not isinstance(body, dict)
            or stored.get("sha256") != _digest(body)):
        return None, "corrupt"
    return body, "ok"


async def save(checkpoint: dict[str, Any], *, run_id: str | None = None,
               session_id: str | None = None, store: Any = None) -> bool:
    """Mirror *checkpoint* as its session's latest; the old latest becomes previous. Never raises.

    *store* (a ``RunStore``) writes beside that store's runs; default: the process store.
    """
    session = str(session_id or checkpoint.get("session_id") or "")
    if not session:
        return False
    try:
        table = (table_for(store._db, RUN_CHECKPOINTS, _memory) if store is not None
                 else _checkpoints())
        doc = {"session_id": session, "run_id": run_id, "latest": seal(checkpoint),
               "previous": None, "schema": CHECKPOINT_SCHEMA, "updated_at": time.time()}
        if await table.insert_if_absent(session, doc):
            return True
        current = await table.get(session) or {}
        prior, status = unseal(current.get("latest"))
        # Keep the last good one as previous: never let a corrupt latest evict it.
        doc["previous"] = seal(prior) if prior is not None else current.get("previous")
        if status == "corrupt":
            log.warning("checkpoint mirror: latest of %s was corrupt; kept the previous", session)
        return await table.compare_and_set(session, {}, doc)
    except Exception:
        log.warning("checkpoint mirror: could not save session %s", session, exc_info=True)
        return False


async def load_latest(session_id: str) -> list[dict[str, Any]]:
    """The intact mirrored checkpoints of *session_id*, newest first (empty when none). Never raises."""
    try:
        doc = await _checkpoints().get(session_id)
    except Exception:
        log.warning("checkpoint mirror: could not load session %s", session_id, exc_info=True)
        return []
    if not doc:
        return []
    out: list[dict[str, Any]] = []
    for slot in ("latest", "previous"):
        body, status = unseal(doc.get(slot))
        if status == "corrupt":
            log.warning("checkpoint mirror: %s checkpoint of %s failed its integrity check; "
                        "skipped", slot, session_id)
        if body is not None:
            out.append(body)
    return out


async def health(session_id: str) -> dict[str, Any]:
    """What is stored for *session_id*: each slot's status and whether a resume is possible."""
    try:
        doc = await _checkpoints().get(session_id)
    except Exception:
        return {"session_id": session_id, "readable": False, "usable": False,
                "latest": "unknown", "previous": "unknown"}
    doc = doc or {}
    latest, previous = unseal(doc.get("latest"))[1], unseal(doc.get("previous"))[1]
    usable = latest in ("ok", "legacy") or previous in ("ok", "legacy")
    return {"session_id": session_id, "readable": True, "usable": usable, "latest": latest,
            "previous": previous, "fell_back": latest == "corrupt" and usable,
            "updated_at": doc.get("updated_at")}


async def clear(session_id: str) -> None:
    """Drop the mirrored checkpoints of *session_id* (the session completed). Never raises."""
    try:
        await _checkpoints().compare_and_set(session_id, {}, {"latest": None, "previous": None,
                                                               "updated_at": time.time()})
    except Exception:
        log.warning("checkpoint mirror: could not clear session %s", session_id, exc_info=True)
