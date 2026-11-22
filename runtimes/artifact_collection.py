"""runtimes/artifact_collection.py — store a runtime task's output files on its bound run."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from packages.config import runs_settings
from packages.runs import task_binding
from packages.runs.artifacts import ArtifactStore
from runtimes.tracking import RuntimeArtifact

log = logging.getLogger("qwen-proxy")


def _read_text(path: str, limit: int) -> str | None:
    """File content as text, or ``None`` when binary or over *limit* bytes."""
    # O_NOFOLLOW: a file swapped for a symlink after the scan must not be read.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


async def _store_one(store: ArtifactStore, run_id: str, runtime_id: str,
                     art: RuntimeArtifact) -> None:
    limit = runs_settings.artifact_max_bytes()
    text = await asyncio.to_thread(_read_text, art.path, limit) if art.path else None
    if text is not None:
        await store.put(run_id, art.name, text, agent_id=runtime_id,
                        extra={"runtime": runtime_id})
        return
    # Binary or oversized: keep a reference, never the bytes.
    ref = art.uri or f"file://{art.path}"
    await store.put(run_id, art.name, ref, mime_type="text/uri-list", agent_id=runtime_id,
                    extra={"runtime": runtime_id, "reference": True, "size": art.size})


async def collect_run_artifacts(adapters: list[Any], task_id: str) -> int:
    """Store every artifact the adapters list for *task_id* on the current bound run.

    Returns how many were stored; 0 when no recording run is bound. One failing
    artifact is logged and skipped so it cannot hide the others.
    """
    binding = task_binding.current_run.get()
    if binding is None or not binding.recording:
        return 0
    store = ArtifactStore(binding.store)
    stored = 0
    for adapter in adapters:
        for art in await adapter.list_artifacts(task_id):
            try:
                await _store_one(store, binding.run_id, adapter.RUNTIME_ID, art)
                stored += 1
            except Exception as exc:
                log.warning("Runtime artifact %s of task %s not stored: %s", art.name, task_id, exc)
    return stored
