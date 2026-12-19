"""Storage backends for the durable run tests: memory, a real ``MongoStore`` over the
hermetic Motor fake, a real file backed ``SQLiteStore``, and ``mongo_live``: two real
Motor clients on a fresh database of the MongoDB at ``settings.mongo_url``, skipped when
none answers (mark such tests ``live``).

``open_pair`` returns two handles on the *same* database, standing in for two
processes (memory has no second process, so it returns the same handle twice).
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
from packages.storage.mongo import MongoStore
from packages.storage.sqlite import SQLiteStore
from tests._fake_motor import FakeMotorDb

BACKENDS = ("memory", "mongo", "sqlite")
SHARED_BACKENDS = ("mongo", "sqlite")


def mongo_store(shared: FakeMotorDb) -> MongoStore:
    """A real ``MongoStore`` whose lazy Motor database is the hermetic fake."""
    store = MongoStore()
    store._get_db = lambda: shared  # type: ignore[method-assign]
    return store


def _is_local_mongo(url: str) -> bool:
    """True when every host in the MongoDB URL is this machine."""
    from pymongo.uri_parser import parse_uri

    try:
        hosts = [h for h, _ in parse_uri(url)["nodelist"]]
    except Exception:  # noqa: BLE001 — an SRV or malformed URL is not local
        return False
    return bool(hosts) and all(h in ("localhost", "127.0.0.1", "::1") for h in hosts)


@asynccontextmanager
async def _live_mongo_pair() -> AsyncIterator[tuple[Any, Any]]:
    """Two ``MongoStore``s, each with its own Motor client (two processes), on one fresh DB."""
    import uuid

    from motor.motor_asyncio import AsyncIOMotorClient

    from packages.config.settings import settings

    if not _is_local_mongo(settings.mongo_url):  # never create or drop a DB on a shared cluster
        pytest.skip("MONGO_URL is not a local MongoDB; the live run tests use localhost only")
    clients = [AsyncIOMotorClient(settings.mongo_url, serverSelectionTimeoutMS=1500)
               for _ in range(2)]
    try:
        await clients[0].admin.command("ping")
    except Exception:  # noqa: BLE001 — no MongoDB here: skip, never fake it
        for client in clients:
            client.close()
        pytest.skip(f"no MongoDB reachable at {settings.mongo_url}")
    name = f"runs_live_{uuid.uuid4().hex[:12]}"
    stores = []
    for client in clients:
        store = MongoStore()
        db = client[name]
        store._get_db = (lambda d: (lambda: d))(db)  # type: ignore[method-assign]
        stores.append(store)
    try:
        yield stores[0], stores[1]
    finally:
        await clients[0].drop_database(name)
        for client in clients:
            client.close()


@asynccontextmanager
async def open_pair(kind: str, tmp_path: Path) -> AsyncIterator[tuple[Any, Any]]:
    """Two db handles on one database for *kind* (``None`` for memory)."""
    if kind == "memory":
        yield None, None
        return
    if kind == "mongo_live":
        async with _live_mongo_pair() as pair:
            yield pair
        return
    if kind == "mongo":
        shared = FakeMotorDb()
        yield mongo_store(shared), mongo_store(shared)
        return
    path = str(tmp_path / "runs.db")
    a, b = SQLiteStore(path), SQLiteStore(path)
    # Open the two connections one after the other: SQLiteStore's first connect
    # switches the file to WAL, and two first connects racing on a brand new file
    # can fail with "database is locked" (pre-existing, startup only).
    await a._get_conn()
    await b._get_conn()
    try:
        yield a, b
    finally:
        await a.close()
        await b.close()
