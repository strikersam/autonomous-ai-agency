"""The egress meter counts what the backend sends, per destination.

Render bills outbound bandwidth (5 GB/month included); the workspace was suspended
at 6.9 GB on 2026-11-16 with no way to see which destination took it.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from packages.telemetry import egress_meter as em


@pytest.fixture
def meter(monkeypatch):
    """Install the httpx meter for this test only, and restore httpx afterwards."""
    target = "_send_single_request" if hasattr(httpx.Client, "_send_single_request") else "send"
    monkeypatch.setattr(httpx.Client, target, getattr(httpx.Client, target))
    monkeypatch.setattr(httpx.AsyncClient, target, getattr(httpx.AsyncClient, target))
    monkeypatch.setattr(em, "_installed_httpx", False)
    em.reset()
    assert em.install_httpx_meter() is True
    yield em
    em.reset()


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"ok": True})


def test_sync_requests_are_counted_per_host_with_their_body(meter) -> None:
    body = b"x" * 10_000
    with httpx.Client(transport=httpx.MockTransport(_ok)) as client:
        client.post("https://integrate.api.nvidia.com/v1/chat/completions", content=body)
        client.get("https://api.github.com/repos/a/b")
    snap = meter.snapshot()
    assert snap["integrate.api.nvidia.com"] >= 10_000
    assert 0 < snap["api.github.com"] < 2_000, "a GET counts its headers only"


def test_async_requests_are_counted_too(meter) -> None:
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(_ok)) as client:
            await client.post("https://cloud.langfuse.com/api/public/ingestion", content=b"y" * 5000)

    asyncio.run(go())
    assert meter.snapshot()["cloud.langfuse.com"] >= 5000


def test_installing_twice_does_not_double_count(meter) -> None:
    assert meter.install_httpx_meter() is False
    with httpx.Client(transport=httpx.MockTransport(_ok)) as client:
        client.post("https://h.example/x", content=b"z" * 1000)
    assert meter.snapshot()["h.example"] < 2000


def test_mongo_writes_are_counted_by_bson_size_and_reads_are_not() -> None:
    em.reset()
    listener = em._mongo_listener()
    doc = {"update": "tasks", "updates": [{"q": {"_id": 1}, "u": {"logs": ["l" * 4000]}}]}
    listener.started(SimpleNamespace(command_name="update", command=doc))
    listener.started(SimpleNamespace(command_name="find", command={"find": "tasks"}))
    snap = em.snapshot()
    assert snap["mongodb:update"] >= 4000
    assert not any(k == "mongodb:find" for k in snap)


def test_a_broken_request_object_is_not_counted_and_does_not_raise() -> None:
    assert em._request_bytes(object()) == 0
    em.record("x", 0)
    em.record("x", -5)
    assert "x" not in em.snapshot()


def test_the_report_line_names_the_top_senders() -> None:
    em.reset()
    em.record("integrate.api.nvidia.com", 3 * 1_048_576)
    em.record("mongodb:update", 1 * 1_048_576)
    line = em.report_line()
    assert "4.00 MB sent" in line
    assert line.index("integrate.api.nvidia.com") < line.index("mongodb:update")
    em.reset()


# ── Started before any MongoDB client exists (verifier finding, 2026-11-27) ───
# pymongo's monitoring.register only reaches clients created afterwards, and the
# first version started the meter from packages/ai/brain.py, which the server only
# imports lazily, after its main Motor client exists: Atlas writes went unmeasured.

import re as _re
from pathlib import Path as _Path

_ROOT = _Path(__file__).resolve().parent.parent
_CLIENT_IMPORT = _re.compile(
    r"^\s*(from|import)\s+(db\b|motor|pymongo|backend\.|services\.|packages\.storage|tasks\.|agent\.)"
)


def _start_line_and_first_client_import(path: _Path) -> tuple[int, int]:
    lines = path.read_text(encoding="utf-8").splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.strip() == "_start_egress_meter()")
    first = next((i for i, ln in enumerate(lines) if _CLIENT_IMPORT.match(ln)), len(lines))
    return start, first


def test_every_entry_point_starts_the_meter_before_any_client_import() -> None:
    for name in ("proxy.py", "backend/server.py", "worker_main.py"):
        start, first = _start_line_and_first_client_import(_ROOT / name)
        assert start < first, f"{name}: the meter must start before line {first + 1} imports a client"


def test_the_live_service_entry_point_is_covered() -> None:
    """The live Dockerfile runs `uvicorn proxy:app`; proxy.py must start the meter."""
    dockerfile = (_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "proxy:app" in dockerfile
    assert "_start_egress_meter()" in (_ROOT / "proxy.py").read_text(encoding="utf-8")


def test_the_meter_stays_off_under_the_test_suite() -> None:
    assert em.start_unless_testing() is False
    from pymongo import monitoring

    assert not any(type(l).__name__ == "_WriteBytes" for l in monitoring._LISTENERS.command_listeners)
