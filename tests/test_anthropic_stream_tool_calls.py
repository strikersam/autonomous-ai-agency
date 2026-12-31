"""Streaming ``POST /v1/messages``: tool calls and the real stop reason (issue #2301, item 1).

The stream used to forward text only and to end every reply with ``end_turn``, so a
streaming client never saw a tool call. Text-only streams must keep their exact bytes.
"""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from tests.gateway_support import (  # noqa: F401 — fixtures
    clear_dependency_overrides,
    gateway_env,
    make_client,
)


def _call(index: int | None, arguments: str | None = None, call_id: str = "", name: str = "") -> dict[str, Any]:
    call: dict[str, Any] = {"function": {}}
    if index is not None:
        call["index"] = index
    if call_id:
        call |= {"id": call_id, "type": "function"}
    if name:
        call["function"]["name"] = name
    if arguments is not None:
        call["function"]["arguments"] = arguments
    return call


def _upstream_bytes(deltas: list[dict[str, Any]], finish: str | None, usage: dict | None = None) -> bytes:
    choices = [{"index": 0, "delta": d, "finish_reason": None} for d in deltas]
    choices.append({"index": 0, "delta": {}, "finish_reason": finish})
    lines = [{"choices": [c]} for c in choices]
    if usage:
        lines.append({"choices": [], "usage": usage})
    return b"".join(b"data: " + json.dumps(line).encode() + b"\n\n" for line in lines) + b"data: [DONE]\n\n"


def _raw(gateway_env, upstream: bytes, status: int = 200) -> str:
    client, _, _ = make_client(gateway_env, lambda _r: httpx.Response(status, content=upstream))
    body = {"model": "claude-test", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
    return client.post("/v1/messages", json=body).text


def _events(gateway_env, deltas: list[dict[str, Any]], finish: str | None) -> list[dict[str, Any]]:
    raw = _raw(gateway_env, _upstream_bytes(deltas, finish))
    return [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ")]


def _message(events: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """Rebuild the message as a client does, and check that blocks come one after the other."""
    blocks: list[dict[str, Any]] = []
    open_index: int | None = None
    stop_reason = ""
    for event in events:
        kind = event["type"]
        if kind == "content_block_start":
            assert open_index is None and event["index"] == len(blocks)
            open_index = event["index"]
            blocks.append({**event["content_block"], "json": ""})
        elif kind == "content_block_delta":
            assert event["index"] == open_index
            delta = event["delta"]
            if delta["type"] == "text_delta":
                blocks[open_index]["text"] += delta["text"]
            else:
                blocks[open_index]["json"] += delta["partial_json"]
        elif kind == "content_block_stop":
            assert event["index"] == open_index
            open_index = None
        elif kind == "message_delta":
            stop_reason = event["delta"]["stop_reason"]
    assert open_index is None and events[-1]["type"] == "message_stop"
    return blocks, stop_reason


def _tools(blocks: list[dict[str, Any]]) -> list[tuple[str, str, Any]]:
    return [(b["id"], b["name"], json.loads(b["json"])) for b in blocks if b["type"] == "tool_use"]


def test_one_tool_call_is_streamed(gateway_env):
    events = _events(gateway_env, [
        {"role": "assistant", "content": None, "tool_calls": [_call(0, "", "call_1", "Read")]},
        {"tool_calls": [_call(0, '{"file_')]},
        {"tool_calls": [_call(0, 'path": "/a.py"}')]},
    ], "tool_calls")
    blocks, stop_reason = _message(events)
    assert _tools(blocks) == [("call_1", "Read", {"file_path": "/a.py"})]
    assert len(blocks) == 1  # no empty text block beside it
    assert blocks[0]["input"] == {}
    assert stop_reason == "tool_use"
    fragments = [e["delta"]["partial_json"] for e in events if e["type"] == "content_block_delta"]
    assert fragments == ['{"file_', 'path": "/a.py"}']  # passed on as they arrive


def test_parallel_tool_calls_with_interleaved_fragments(gateway_env):
    blocks, stop_reason = _message(_events(gateway_env, [
        {"tool_calls": [_call(0, "", "call_1", "Read"), _call(1, "", "call_2", "Grep")]},
        {"tool_calls": [_call(0, '{"path": ')]},
        {"tool_calls": [_call(1, '{"pattern"')]},
        {"tool_calls": [_call(0, '"/a.py"}')]},
        {"tool_calls": [_call(1, ': "x{}"}')]},
    ], "tool_calls"))
    assert _tools(blocks) == [("call_1", "Read", {"path": "/a.py"}), ("call_2", "Grep", {"pattern": "x{}"})]
    assert stop_reason == "tool_use"


def test_a_second_tool_is_sent_live_once_the_first_is_complete(gateway_env):
    events = _events(gateway_env, [
        {"tool_calls": [_call(0, '{"a": 1}', "call_1", "Read")]},
        {"tool_calls": [_call(1, '{"b"', "call_2", "Grep")]},
        {"tool_calls": [_call(1, ": 2}")]},
    ], "tool_calls")
    assert [name for _, name, _ in _tools(_message(events)[0])] == ["Read", "Grep"]
    assert [e["delta"]["partial_json"] for e in events if e["type"] == "content_block_delta"] == [
        '{"a": 1}', '{"b"', ": 2}"]


@pytest.mark.parametrize("index", [0, None])
def test_whole_parallel_calls_that_share_an_index(gateway_env, index):
    """Some servers send each parallel call whole, all with index 0 or without one."""
    blocks, _ = _message(_events(gateway_env, [
        {"tool_calls": [_call(index, '{"a": 1}', "call_1", "Read"), _call(index, '{"b": 2}', "call_2", "Read")]},
    ], "tool_calls"))
    assert _tools(blocks) == [("call_1", "Read", {"a": 1}), ("call_2", "Read", {"b": 2})]


def test_a_tool_without_id_or_arguments_gets_an_id(gateway_env):
    blocks, _ = _message(_events(gateway_env, [{"tool_calls": [_call(0, None, "", "Now")]}], "tool_calls"))
    assert blocks[0]["name"] == "Now" and blocks[0]["id"].startswith("toolu_") and blocks[0]["json"] == ""


def test_text_then_a_tool_then_text(gateway_env):
    blocks, stop_reason = _message(_events(gateway_env, [
        {"role": "assistant", "content": "Let me "}, {"content": "look."},
        {"tool_calls": [_call(0, '{"path": "/a.py"}', "call_1", "Read")]}, {"content": "Done."},
    ], "tool_calls"))
    assert [b["type"] for b in blocks] == ["text", "tool_use", "text"]
    assert blocks[0]["text"] == "Let me look." and blocks[2]["text"] == "Done."
    assert _tools(blocks) == [("call_1", "Read", {"path": "/a.py"})]
    assert stop_reason == "tool_use"


@pytest.mark.parametrize("finish, expected", [
    ("length", "max_tokens"), ("content_filter", "refusal"), ("stop", "end_turn"), (None, "end_turn"),
])
def test_stop_reason_comes_from_the_upstream(gateway_env, finish, expected):
    blocks, stop_reason = _message(_events(gateway_env, [{"content": "Half an ans"}], finish))
    assert blocks[0]["text"] == "Half an ans"
    assert stop_reason == expected


def test_a_cut_off_tool_call_reports_the_cut(gateway_env):
    blocks, stop_reason = _message(_events(gateway_env, [
        {"tool_calls": [_call(0, '{"path": "/a', "call_1", "Read")]},
    ], "length"))
    assert blocks[0]["json"] == '{"path": "/a'
    assert stop_reason == "max_tokens"


# ── Unchanged streams: the exact bytes master sent before this change ────────

_OPENING = (
    'event: message_start\ndata: {"type":"message_start","message":{"id":"ID","type":"message","role":"assistant",'
    '"content":[],"model":"claude-test","stop_reason":null,"stop_sequence":null,"usage":{"input_tokens":0,'
    '"output_tokens":1,"cache_read_input_tokens":0,"cache_creation_input_tokens":0}}}\n\n'
    'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
    'event: ping\ndata: {"type":"ping"}\n\n'
)


def _delta(text: str) -> str:
    return ('event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":'
            '{"type":"text_delta","text":"%s"}}\n\n' % text)


def _closing(tokens: int) -> str:
    return (
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},'
        '"usage":{"output_tokens":%d}}\n\n'
        'event: message_stop\ndata: {"type":"message_stop"}\n\n' % tokens
    )


@pytest.mark.parametrize("deltas, usage, expected", [
    ([{"role": "assistant", "content": ""}, {"content": "Hello"}, {"content": " there"}],
     {"prompt_tokens": 7, "completion_tokens": 5}, _OPENING + _delta("Hello") + _delta(" there") + _closing(5)),
    ([{"content": "Hello there"}], None, _OPENING + _delta("Hello there") + _closing(2)),
    ([], None, _OPENING + _closing(0)),
])
def test_text_only_streams_are_unchanged(gateway_env, deltas, usage, expected):
    raw = _raw(gateway_env, _upstream_bytes(deltas, "stop", usage))
    message_id = json.loads(raw.splitlines()[1][6:])["message"]["id"]
    assert raw.replace(message_id, "ID") == expected


def test_an_upstream_error_is_unchanged(gateway_env):
    raw = _raw(gateway_env, b'{"error": "secret detail"}', status=500)
    message_id = json.loads(raw.splitlines()[1][6:])["message"]["id"]
    assert raw.replace(message_id, "ID") == _OPENING + (
        'event: error\ndata: {"type":"error","error":{"type":"api_error","message":"Upstream error 500"}}\n\n')


def test_whole_calls_without_an_id_that_share_an_index_stay_apart(gateway_env):
    def part(name: str | None, arguments: Any) -> dict[str, Any]:
        function = {"arguments": arguments} | ({"name": name} if name else {})
        return {"tool_calls": [{"index": 0, "function": function}]}

    def _names(deltas):
        blocks, _ = _message(_events(gateway_env, deltas, "tool_calls"))
        return [(b["name"], b["json"]) for b in blocks if b["type"] == "tool_use"]

    def shown(deltas):
        blocks, _ = _message(_events(gateway_env, deltas, "tool_calls"))
        return [(name, arguments) for _, name, arguments in _tools(blocks)]

    assert shown([part("R", '{"a":1}'), part("W", '{"a":2}')]) == [("R", {"a": 1}), ("W", {"a": 2})]
    assert _names([part("R", ""), part("W", '{"a":2}')]) == [("R", ""), ("W", '{"a":2}')]
    assert _names([part("R", {}), part("R", {})]) == [("R", "{}"), ("R", "{}")]
    # A server that repeats the name with every fragment still sends one call.
    assert _names([part("R", '{"a":1}'), part("R", "\n")]) == [("R", '{"a":1}\n')]
    assert shown([part("R", '{"a"'), part("R", ":1}"), part("R", "")]) == [("R", {"a": 1})]
