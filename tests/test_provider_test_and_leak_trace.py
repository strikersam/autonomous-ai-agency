"""Provider Test button for a tunnelled Ollama, and naming a leaked sandbox session.

Regressions (2026-12-13): the dashboard's Test on an ``ollama`` record behind a
key-protected tunnel called ``<base>/v1/api/tags`` without the key, got 401, and
still reported ``ok`` with zero models. A sandbox SDK session leaked in production
surfaced only as asyncio's "Unclosed client session", naming no code.
"""
from __future__ import annotations

import asyncio
import gc
import logging

import httpx
import pytest


class _Recorder:
    calls: list[tuple[str, dict]] = []
    status = 200

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None):
        _Recorder.calls.append((url, dict(headers or {})))
        body = {"models": [{"name": "qwen3.6:35b-a3b"}]}
        return httpx.Response(_Recorder.status, json=body, request=httpx.Request("GET", url))


@pytest.fixture()
def recorder(monkeypatch):
    import backend.server as server

    _Recorder.calls, _Recorder.status = [], 200
    monkeypatch.setattr(server.httpx, "AsyncClient", _Recorder)
    return server


def test_ollama_test_strips_v1_and_sends_the_key(recorder):
    prov = {"type": "ollama", "base_url": "https://pc.ngrok-free.dev/v1", "api_key": "k-home"}
    models = asyncio.run(recorder._list_ollama_provider_models(prov))
    assert models == ["qwen3.6:35b-a3b"]
    url, headers = _Recorder.calls[0]
    assert url == "https://pc.ngrok-free.dev/api/tags"
    assert headers == {"Authorization": "Bearer k-home"}


def test_ollama_test_reports_a_401_as_a_failure(recorder):
    _Recorder.status = 401
    prov = {"type": "ollama", "base_url": "https://pc.ngrok-free.dev/v1", "api_key": "wrong"}
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(recorder._list_ollama_provider_models(prov))


def test_keyless_local_ollama_sends_no_auth_header(recorder):
    asyncio.run(recorder._list_ollama_provider_models(
        {"type": "ollama", "base_url": "http://127.0.0.1:11434"}))
    assert _Recorder.calls[0] == ("http://127.0.0.1:11434/api/tags", {})


class _Session:
    pass


def _open_and_drop(close: bool) -> None:
    from services.sandbox_leak_trace import mark_closed, track_open

    session = _Session()
    watch = track_open(session, "daytona", "sb-123")
    if close:
        mark_closed(watch)
    del session


def test_leaked_session_logs_where_it_was_opened(caplog):
    with caplog.at_level(logging.ERROR, logger="qwen-proxy"):
        _open_and_drop(close=False)
        gc.collect()
    leaks = [r.getMessage() for r in caplog.records if "Sandbox session leaked" in r.getMessage()]
    assert len(leaks) == 1
    assert "provider=daytona sandbox=sb-123" in leaks[0]
    assert "_open_and_drop" in leaks[0]


def test_closed_session_logs_nothing(caplog):
    with caplog.at_level(logging.ERROR, logger="qwen-proxy"):
        _open_and_drop(close=True)
        gc.collect()
    assert not [r for r in caplog.records if "Sandbox session leaked" in r.getMessage()]


def test_sandbox_session_close_disarms_the_leak_report(monkeypatch):
    from services import e2b_sandbox
    from services.sandbox_leak_trace import track_open

    session = object.__new__(e2b_sandbox.E2BSandboxSession)
    session._closed, session._sandbox = False, None
    session._leak_watch = track_open(session, "daytona", "sb-9")
    asyncio.run(session.close())
    assert not session._leak_watch.alive


def test_sessions_open_at_interpreter_exit_are_not_reported():
    from services.sandbox_leak_trace import track_open

    session = _Session()
    assert track_open(session, "daytona", "sb-1").atexit is False
