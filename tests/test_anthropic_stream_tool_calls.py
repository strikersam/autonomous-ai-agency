"""Streaming ``/v1/messages``: tool calls and the real stop reason reach the client.

Regression: the stream forwarded only text and always ended in ``end_turn``, so a
streaming client (Claude Code) never saw a tool call. These drive the real proxy
app against a mocked upstream.
"""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from tests.gateway_support import gateway_env, make_client  # noqa: F401

USAGE = {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 5}}


def _delta(finish: str | None = None, **delta: Any) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _call(index: int | None, args: str | None = None, *, id: str | None = None,
          name: str | None = None) -> dict[str, Any]:
    call: dict[str, Any] = {"function": {}}
    if index is not None:
        call["index"] = index
    if id is not None:
        call["id"] = id
    if name is not None:
        call["function"]["name"] = name
    if args is not None:
        call["function"]["arguments"] = args
    return call


def _tools(*calls: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
    return _delta(finish, tool_calls=list(calls))


@pytest.fixture
def run(gateway_env):  # noqa: F811
    """Stream *chunks* through the proxy; returns (raw body, parsed events, observations)."""
    import proxy

    def _run(*chunks: dict[str, Any], status: int = 200):
        body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        client, _, observations = make_client(
            gateway_env, lambda _r: httpx.Response(status, content=body.encode()),
        )
        resp = client.post("/v1/messages", json={
            "model": "claude-x", "max_tokens": 50, "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert resp.status_code == 200
        events = [json.loads(line[6:]) for line in resp.text.splitlines() if line.startswith("data: ")]
        return resp.text, events, observations

    yield _run
    proxy.app.dependency_overrides.clear()


def _blocks(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Assemble the reply as a strict client would: one open block, indexes in order."""
    blocks: list[dict[str, Any]] = []
    is_open = False
    for event in events:
        if event["type"] == "content_block_start":
            assert not is_open and event["index"] == len(blocks)
            blocks.append({**event["content_block"], "json": ""})
            is_open = True
        elif event["type"] == "content_block_delta":
            assert is_open and event["index"] == len(blocks) - 1
            delta, block = event["delta"], blocks[-1]
            if delta["type"] == "text_delta":
                assert block["type"] == "text"
                block["text"] += delta["text"]
            else:
                assert block["type"] == "tool_use" and delta["type"] == "input_json_delta"
                block["json"] += delta["partial_json"]
        elif event["type"] == "content_block_stop":
            assert is_open and event["index"] == len(blocks) - 1
            is_open = False
    assert not is_open
    return blocks


def _tool_uses(events: list[dict[str, Any]]) -> list[tuple[str, str, Any]]:
    return [
        (b["id"], b["name"], json.loads(b["json"] or "{}"))
        for b in _blocks(events) if b["type"] == "tool_use"
    ]


def _stop_reason(events: list[dict[str, Any]]) -> str:
    assert [e["type"] for e in events[-2:]] == ["message_delta", "message_stop"]
    return events[-2]["delta"]["stop_reason"]


def test_one_tool_call_is_streamed(run):
    _, events, _ = run(
        _tools(_call(0, "", id="call_1", name="Read")),
        _tools(_call(0, '{"path":')), _tools(_call(0, '"a.py"}')),
        _delta("tool_calls"), USAGE,
    )
    assert _tool_uses(events) == [("call_1", "Read", {"path": "a.py"})]
    assert len(_blocks(events)) == 1  # no empty text block in front of it
    assert _stop_reason(events) == "tool_use"
    # The arguments arrive as fragments, not in one piece at the end.
    assert sum(e["type"] == "content_block_delta" for e in events) == 2


def test_parallel_tools_with_interleaved_fragments(run):
    _, events, _ = run(
        _tools(_call(0, "", id="call_1", name="Read"), _call(1, "", id="call_2", name="Grep")),
        _tools(_call(1, '{"q":')), _tools(_call(0, '{"path":')),
        _tools(_call(1, '"x"}')), _tools(_call(0, '"a.py"}')),
        _delta("tool_calls"), USAGE,
    )
    assert _tool_uses(events) == [
        ("call_1", "Read", {"path": "a.py"}), ("call_2", "Grep", {"q": "x"}),
    ]


@pytest.mark.parametrize("index", [0, None])
def test_parallel_tools_without_distinct_indexes(run, index):
    _, events, _ = run(
        _tools(_call(index, '{"a":1}', id="call_1", name="Read")),
        _tools(_call(index, '{"b":2}', id="call_2", name="Read")),
        _delta("tool_calls"), USAGE,
    )
    assert _tool_uses(events) == [("call_1", "Read", {"a": 1}), ("call_2", "Read", {"b": 2})]


def test_text_then_tool(run):
    _, events, observations = run(
        _delta(role="assistant", content="Let me "), _delta(content="look."),
        _tools(_call(0, "{}", id="call_1", name="List")), _delta("tool_calls"), USAGE,
    )
    blocks = _blocks(events)
    assert [b["type"] for b in blocks] == ["text", "tool_use"]
    assert blocks[0]["text"] == "Let me look."
    assert observations[0]["output_text"] == "Let me look."


def test_text_after_a_tool_is_kept(run):
    _, events, _ = run(
        _tools(_call(0, '{"a":', id="call_1", name="Read")), _delta(content="Done."),
        _tools(_call(0, "1}")), _delta("tool_calls"), USAGE,
    )
    blocks = _blocks(events)
    assert [b["type"] for b in blocks] == ["tool_use", "text"]
    assert json.loads(blocks[0]["json"]) == {"a": 1}
    assert blocks[1]["text"] == "Done."


def test_tool_without_id_or_arguments_gets_an_id(run):
    _, events, _ = run(_tools(_call(0, name="List")), _delta("tool_calls"), USAGE)
    [(tool_id, name, arguments)] = _tool_uses(events)
    assert tool_id.startswith("toolu_") and name == "List" and arguments == {}


@pytest.mark.parametrize(("finish", "expected"), [
    ("stop", "end_turn"), ("length", "max_tokens"), (None, "end_turn"),
])
def test_stop_reason_of_a_text_reply(run, finish, expected):
    _, events, _ = run(_delta(content="hi"), _delta(finish), USAGE)
    assert _stop_reason(events) == expected


@pytest.mark.parametrize(("finish", "expected"), [
    ("stop", "tool_use"), (None, "tool_use"), ("length", "max_tokens"),
])
def test_stop_reason_when_tools_were_called(run, finish, expected):
    _, events, _ = run(_tools(_call(0, "{}", id="c", name="List")), _delta(finish), USAGE)
    assert _stop_reason(events) == expected


@pytest.mark.parametrize("bad", [
    _delta(tool_calls=1), _delta(tool_calls=True), _delta(tool_calls=["x"]),
    _tools({}), _tools({"index": 0}), _tools({"index": 0, "function": "oops"}),
    _tools(_call(0, "{}", id="call_1")),  # never gets a name
    _delta({"reason": "stop"}), _delta(["stop"]),
])
def test_malformed_chunks_neither_abort_the_stream_nor_invent_a_tool(run, bad):
    _, events, observations = run(_delta(content="hi"), bad, _delta("stop"), USAGE)
    assert [(b["type"], b["text"]) for b in _blocks(events)] == [("text", "hi")]
    assert _stop_reason(events) == "end_turn"
    assert observations[0]["completion_tokens"] == 5


def test_index_missing_on_the_first_fragment_only(run):
    _, events, _ = run(
        _tools(_call(None, '{"a":', id="call_1", name="Read")), _tools(_call(0, "1}")),
        _delta("tool_calls"), USAGE,
    )
    assert _tool_uses(events) == [("call_1", "Read", {"a": 1})]


def test_arguments_before_the_name_stay_with_their_call(run):
    _, events, _ = run(
        _tools(_call(0, "{}", id="call_1", name="Read")), _tools(_call(1, '{"q":')),
        _tools(_call(1, "1}", id="call_2", name="Grep")), _delta("tool_calls"), USAGE,
    )
    assert _tool_uses(events) == [("call_1", "Read", {}), ("call_2", "Grep", {"q": 1})]


def test_tool_only_reply_without_usage_is_estimated(run):
    _, events, observations = run(
        _tools(_call(0, json.dumps({"text": "x" * 400}), id="c", name="Write")),
        _delta("tool_calls"),
    )
    assert events[-2]["usage"]["output_tokens"] >= 100
    assert observations[0]["completion_tokens"] >= 100


# Event order recorded from the code before tool calls were supported.
_TEXT_ONLY_TYPES = [
    "message_start", "content_block_start", "ping", "content_block_delta",
    "content_block_delta", "content_block_stop", "message_delta", "message_stop",
]


def test_text_only_stream_is_unchanged(run):
    raw, events, _ = run(_delta(role="assistant", content=""), _delta(content="hel"),
                         _delta(content="lo"), _delta("stop"), USAGE)
    assert [e["type"] for e in events] == _TEXT_ONLY_TYPES
    assert raw.partition("event: content_block_start\n")[2] == (
        'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        'event: ping\ndata: {"type":"ping"}\n\n'
        'event: content_block_delta\n'
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hel"}}\n\n'
        'event: content_block_delta\n'
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"lo"}}\n\n'
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
        'event: message_delta\n'
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},'
        '"usage":{"output_tokens":5}}\n\n'
        'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )


def test_empty_and_failed_streams_are_unchanged(run):
    _, events, _ = run(_delta("stop"), USAGE)
    assert [e["type"] for e in events] == [t for t in _TEXT_ONLY_TYPES if t != "content_block_delta"]
    _, events, _ = run(status=500)
    assert [e["type"] for e in events] == ["message_start", "content_block_start", "ping", "error"]
