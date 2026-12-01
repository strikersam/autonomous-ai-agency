"""Tests for latency/TTFT observability in chat_handlers.

Covers:
- _post_with_fallback returns (response, fallback_count) tuple
- _gateway_headers emits X-Request-Latency-Ms and X-Fallback-Count
- _emit_safely forwards latency_ms and ttft_ms to emit_chat_observation
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest


# ── _post_with_fallback ────────────────────────────────────────────────────────


@pytest.fixture
def mock_post_with_retries(monkeypatch):
    """Patch post_with_retries in chat_handlers; returns a list to append responses."""
    responses: list[httpx.Response] = []
    call_index = {"i": 0}

    async def _fake(url, body, headers, retries, *args, **kwargs):
        idx = call_index["i"]
        call_index["i"] += 1
        if idx < len(responses):
            return responses[idx]
        return responses[-1]

    monkeypatch.setattr("chat_handlers.post_with_retries", _fake)
    return responses


def _ok_response(status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"choices": [{"message": {"content": "hi"}}]})


def _server_error() -> httpx.Response:
    return httpx.Response(503, text="upstream error")


async def test_post_with_fallback_no_fallback_needed(mock_post_with_retries):
    """Primary succeeds → fallback_count=0."""
    from chat_handlers import _post_with_fallback

    mock_post_with_retries.append(_ok_response())

    resp, count = await _post_with_fallback("http://up/v1", b'{"model":"a"}', {}, ["b", "c"])

    assert resp.status_code == 200
    assert count == 0


async def test_post_with_fallback_one_fallback(mock_post_with_retries):
    """Primary 5xx, one fallback succeeds → fallback_count=1."""
    from chat_handlers import _post_with_fallback

    mock_post_with_retries.extend([_server_error(), _ok_response()])

    resp, count = await _post_with_fallback("http://up/v1", b'{"model":"a"}', {}, ["b"])

    assert resp.status_code == 200
    assert count == 1


async def test_post_with_fallback_all_fail_returns_last(mock_post_with_retries):
    """All providers return 5xx; fallback_count equals number of fallbacks tried."""
    from chat_handlers import _post_with_fallback

    mock_post_with_retries.extend([_server_error(), _server_error(), _server_error()])

    resp, count = await _post_with_fallback("http://up/v1", b'{"model":"a"}', {}, ["b", "c"])

    assert resp.status_code == 503
    assert count == 2


async def test_post_with_fallback_no_fallback_list(mock_post_with_retries):
    """Empty fallback list: no retries attempted regardless of status."""
    from chat_handlers import _post_with_fallback

    mock_post_with_retries.append(_server_error())

    resp, count = await _post_with_fallback("http://up/v1", b'{"model":"a"}', {}, [])

    assert resp.status_code == 503
    assert count == 0


# ── _gateway_headers ───────────────────────────────────────────────────────────


def test_gateway_headers_latency_included():
    """X-Request-Latency-Ms appears when latency_ms > 0."""
    from chat_handlers import _gateway_headers

    headers = _gateway_headers("auto", "my-model", "user@test", None, latency_ms=123)

    assert headers["X-Request-Latency-Ms"] == "123"


def test_gateway_headers_latency_absent_when_zero():
    """X-Request-Latency-Ms is omitted when latency_ms == 0."""
    from chat_handlers import _gateway_headers

    headers = _gateway_headers("auto", "my-model", "user@test", None, latency_ms=0)

    assert "X-Request-Latency-Ms" not in headers


def test_gateway_headers_fallback_count_included():
    """X-Fallback-Count appears when fallback_count > 0."""
    from chat_handlers import _gateway_headers

    headers = _gateway_headers("auto", "my-model", "user@test", None, fallback_count=2)

    assert headers["X-Fallback-Count"] == "2"


def test_gateway_headers_fallback_count_absent_when_zero():
    """X-Fallback-Count is omitted when fallback_count == 0."""
    from chat_handlers import _gateway_headers

    headers = _gateway_headers("auto", "my-model", "user@test", None, fallback_count=0)

    assert "X-Fallback-Count" not in headers


def test_gateway_headers_both_present():
    """Both latency and fallback_count are included together."""
    from chat_handlers import _gateway_headers

    headers = _gateway_headers("manual", "m", "u", "MISS", provider="p", latency_ms=55, fallback_count=1)

    assert headers["X-Request-Latency-Ms"] == "55"
    assert headers["X-Fallback-Count"] == "1"
    assert headers["X-LLM-Provider"] == "p"
    assert headers["X-Cache"] == "MISS"


# ── _emit_safely passes latency/ttft ──────────────────────────────────────────


async def test_emit_safely_forwards_latency_and_ttft():
    """_emit_safely passes latency_ms and ttft_ms through to emit_chat_observation."""
    captured: dict = {}

    def _fake_emit(**kwargs):
        captured.update(kwargs)

    with patch("chat_handlers.emit_chat_observation", _fake_emit), \
         patch("chat_handlers.finish_current"):
        from chat_handlers import _emit_safely

        await _emit_safely(
            "u@t", "dept", None, "model", [], "output", 10, 20,
            latency_ms=250, ttft_ms=80,
        )

    assert captured["latency_ms"] == 250
    assert captured["ttft_ms"] == 80


async def test_emit_safely_zero_latency_is_passed_through():
    """latency_ms=0 (default) is forwarded as-is; callers may filter it."""
    captured: dict = {}

    def _fake_emit(**kwargs):
        captured.update(kwargs)

    with patch("chat_handlers.emit_chat_observation", _fake_emit), \
         patch("chat_handlers.finish_current"):
        from chat_handlers import _emit_safely

        await _emit_safely("u@t", "dept", None, "model", [], "output", 0, 0)

    assert captured["latency_ms"] == 0
    assert captured["ttft_ms"] == 0
