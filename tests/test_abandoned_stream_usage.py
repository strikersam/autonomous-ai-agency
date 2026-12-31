"""A stream its client abandons is still counted, once (issue #2301, item 2).

Usage used to be recorded only after the last chunk, so a client that disconnected
before it spent nothing of its token quota.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

import chat_handlers
from handlers import anthropic_compat
from packages.gateway import context, token_quota, usage_metrics

_REAL_CLIENT = httpx.AsyncClient
_CHUNKS = 20
_TEXT = "x" * 1100  # longer than the generators' read size, so every chunk goes on at once


def _sse_chunk(text: str) -> bytes:
    return b"data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": text}}]}).encode() + b"\n\n"


def _ndjson_chunk(text: str) -> bytes:
    return json.dumps({"message": {"content": text}, "done": False}).encode() + b"\n"


_SSE_END = b'data: {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 5000}}\n\ndata: [DONE]\n\n'
_NDJSON_END = b'{"message": {"content": ""}, "done": true, "prompt_eval_count": 7, "eval_count": 5000}\n'


def _openai() -> AsyncIterator[bytes]:
    return chat_handlers._stream_openai_chat("http://up/v1", {}, b"{}", "e", "d", "k", "m", [])


def _ollama() -> AsyncIterator[bytes]:
    return chat_handlers._stream_ollama_chat("http://up/api", {}, b"{}", "e", "d", "k", "m", [])


def _anthropic() -> AsyncIterator[bytes]:
    return anthropic_compat._stream_anthropic_sse(
        "http://up/v1", {}, b"{}", "claude-test", "m", "msg_1", "e", "d", "k", [], time.perf_counter())


GENERATORS = pytest.mark.parametrize("make, chunk, end", [
    pytest.param(_openai, _sse_chunk, _SSE_END, id="openai"),
    pytest.param(_ollama, _ndjson_chunk, _NDJSON_END, id="ollama"),
    pytest.param(_anthropic, _sse_chunk, _SSE_END, id="anthropic"),
])


class _Upstream(httpx.AsyncByteStream):
    """Sends its parts, then ends or hangs; notes whether the connection was closed."""

    def __init__(self, parts: list[bytes], hang: bool = False) -> None:
        self.parts, self.hang, self.closed = parts, hang, False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for part in self.parts:
            yield part
        if self.hang:
            await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def recorded(monkeypatch) -> list[dict[str, Any]]:
    """Every usage record, from both places GatewayCall.finish writes to."""
    rows: list[dict[str, Any]] = []
    quota: list[int] = []
    monkeypatch.setattr(token_quota, "record", lambda _consumer, tokens: quota.append(tokens))
    monkeypatch.setattr(usage_metrics, "record_call", lambda **kw: rows.append({**kw, "quota": quota[-1]}))
    for module in (chat_handlers, anthropic_compat):
        monkeypatch.setattr(module, "emit_chat_observation", lambda **_kw: None)
    context._call_var.set(context.GatewayCall(consumer="kid_a", request_id="r1"))
    return rows


def _serve(monkeypatch, upstream: _Upstream) -> _Upstream:
    class Client(_REAL_CLIENT):
        def __init__(self, **kwargs: Any) -> None:
            transport = httpx.MockTransport(lambda _r: httpx.Response(200, stream=upstream))
            super().__init__(**{**kwargs, "transport": transport})

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    return upstream


def _row(rows: list[dict[str, Any]]) -> tuple[int, int, str]:
    assert len(rows) == 1, "usage must be recorded exactly once"
    row = rows[0]
    assert row["quota"] == row["prompt_tokens"] + row["completion_tokens"]
    return row["prompt_tokens"], row["completion_tokens"], row["outcome"]


@GENERATORS
async def test_full_read_records_the_reported_usage(recorded, monkeypatch, make, chunk, end):
    _serve(monkeypatch, _Upstream([chunk(_TEXT)] * _CHUNKS + [end]))
    received = [part async for part in make()]
    assert received
    assert _row(recorded) == (7, 5000, "ok")


@GENERATORS
async def test_full_read_without_usage_is_estimated(recorded, monkeypatch, make, chunk, end):
    _serve(monkeypatch, _Upstream([chunk(_TEXT)] * _CHUNKS))
    async for _ in make():
        pass
    assert _row(recorded) == (0, len(_TEXT) * _CHUNKS // 4, "ok")


@GENERATORS
async def test_closing_part_way_records_what_was_received(recorded, monkeypatch, make, chunk, end):
    upstream = _serve(monkeypatch, _Upstream([chunk(_TEXT)] * _CHUNKS + [end]))
    stream = make()
    for _ in range(10):
        await anext(stream)
    await stream.aclose()  # raises RuntimeError if the generator swallowed GeneratorExit
    prompt, completion, outcome = _row(recorded)
    assert (prompt, outcome) == (0, "abandoned")
    assert 0 < completion < len(_TEXT) * _CHUNKS // 4
    assert upstream.closed
    with pytest.raises(StopAsyncIteration):
        await anext(stream)


@GENERATORS
async def test_cancelling_the_task_records_and_propagates(recorded, monkeypatch, make, chunk, end):
    upstream = _serve(monkeypatch, _Upstream([chunk(_TEXT)] * 4, hang=True))

    async def read() -> None:
        async for _ in make():
            pass

    task = asyncio.create_task(read())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    prompt, completion, outcome = _row(recorded)
    assert (prompt, outcome) == (0, "abandoned")
    assert len(_TEXT) * 3 // 4 <= completion <= len(_TEXT) * 4 // 4
    assert upstream.closed


@GENERATORS
async def test_leaving_before_the_first_chunk_is_recorded(recorded, monkeypatch, make, chunk, end):
    _serve(monkeypatch, _Upstream([], hang=True))

    async def read() -> None:
        async for _ in make():
            pass

    task = asyncio.create_task(read())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _row(recorded) == (0, 0, "abandoned")


async def test_anthropic_stream_closed_after_its_opening_event(recorded, monkeypatch):
    _serve(monkeypatch, _Upstream([], hang=True))
    stream = _anthropic()
    assert b"message_start" in await anext(stream)
    await stream.aclose()
    assert _row(recorded) == (0, 0, "abandoned")


@GENERATORS
async def test_a_client_that_closes_after_the_end_abandoned_nothing(recorded, monkeypatch, make, chunk, end):
    """SDKs close as soon as they have read the last event, before the generator returns."""
    _serve(monkeypatch, _Upstream([chunk("hello") + end]))
    stream = make()
    part = b""
    while not any(mark in part for mark in (b"[DONE]", b'"done": true', b"message_stop")):
        part = await anext(stream)
    await stream.aclose()
    assert _row(recorded) == (7, 5000, "ok")


@GENERATORS
async def test_usage_goes_to_the_call_that_started_the_stream(recorded, monkeypatch, make, chunk, end):
    """The garbage collector may close a stream while another request's call is the active one."""
    _serve(monkeypatch, _Upstream([chunk(_TEXT)] * _CHUNKS))
    stream = make()
    await anext(stream)

    async def close_elsewhere() -> None:
        context._call_var.set(context.GatewayCall(consumer="kid_b", request_id="r2"))
        await stream.aclose()

    await asyncio.create_task(close_elsewhere(), context=contextvars.copy_context())
    _row(recorded)
    assert recorded[0]["consumer"] == "kid_a"


@GENERATORS
async def test_langfuse_is_not_awaited_while_closing(recorded, monkeypatch, make, chunk, end):
    called: list[Callable[..., Any]] = []
    for module in (chat_handlers, anthropic_compat):
        monkeypatch.setattr(module, "emit_chat_observation", lambda **kw: called.append(kw))
    _serve(monkeypatch, _Upstream([chunk(_TEXT)] * _CHUNKS))
    stream = make()
    await anext(stream)
    await stream.aclose()
    assert called == [] and len(recorded) == 1


async def test_a_failing_measurement_does_not_hide_the_cancellation(recorded):
    def broken() -> tuple[int, int, bool]:
        raise ValueError("no usage")

    with pytest.raises(asyncio.CancelledError):
        with context.record_if_abandoned("m", broken):
            raise asyncio.CancelledError
    assert _row(recorded) == (0, 0, "abandoned")


@GENERATORS
async def test_leaving_after_an_upstream_error_abandoned_nothing(recorded, monkeypatch, make, chunk, end):
    transport = httpx.MockTransport(lambda _r: httpx.Response(500, content=b"broken"))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _REAL_CLIENT(transport=transport, **kw))
    stream = make()
    async for part in stream:
        if b"broken" in part or b"api_error" in part:
            break
    await stream.aclose()
    assert recorded == []


def test_the_end_marker_needs_no_space():
    for end in (b"data:[DONE]", b"data: [DONE]", b"data: [DONE]\r"):
        assert chat_handlers._openai_usage_so_far(_sse_chunk("abcd") + end + b"\n\n")[2] is True
