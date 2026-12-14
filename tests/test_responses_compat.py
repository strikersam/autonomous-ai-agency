"""Tests for handlers/responses_compat.py — OpenAI Responses API adapter.

Covers:
  - Input conversion: string, array of items, with and without instructions
  - Output conversion: text content, tool calls, usage renaming
  - Pydantic model validation
  - _safe_json_loads edge cases
  - from_chat_completions_response round-trips
"""
from __future__ import annotations

import pytest
from handlers.responses_compat import (
    ResponsesRequest,
    _extract_text,
    _safe_json_loads,
    from_chat_completions_response,
    to_chat_completions_payload,
)


# ── _extract_text ─────────────────────────────────────────────────────────────


def test_extract_text_string():
    assert _extract_text("hello") == "hello"


def test_extract_text_array():
    parts = [{"type": "input_text", "text": "foo"}, {"type": "input_text", "text": "bar"}]
    assert _extract_text(parts) == "foobar"


def test_extract_text_array_output_text():
    parts = [{"type": "output_text", "text": "result"}]
    assert _extract_text(parts) == "result"


def test_extract_text_skips_unknown_parts():
    parts = [{"type": "image_url", "url": "..."}, {"type": "input_text", "text": "ok"}]
    assert _extract_text(parts) == "ok"


# ── _safe_json_loads ──────────────────────────────────────────────────────────


def test_safe_json_loads_valid():
    assert _safe_json_loads('{"key": "val"}') == {"key": "val"}


def test_safe_json_loads_invalid():
    # Should return the raw string instead of raising
    result = _safe_json_loads("not-json")
    assert result == "not-json"


def test_safe_json_loads_empty():
    assert _safe_json_loads("{}") == {}


# ── ResponsesRequest validation ───────────────────────────────────────────────


def test_request_model_required():
    req = ResponsesRequest(model="gpt-4o", input="hello")
    assert req.model == "gpt-4o"
    assert req.input == "hello"
    assert req.stream is False


def test_request_defaults():
    req = ResponsesRequest(model="gpt-4o", input="")
    assert req.instructions is None
    assert req.tools is None
    assert req.temperature is None
    assert req.max_output_tokens is None
    assert req.previous_response_id is None
    assert req.store is True


def test_request_with_instructions():
    req = ResponsesRequest(model="gpt-4o", input="q", instructions="You are helpful.")
    assert req.instructions == "You are helpful."


# ── to_chat_completions_payload ───────────────────────────────────────────────


def test_string_input_no_instructions():
    req = ResponsesRequest(model="gpt-4o", input="Say hello")
    payload = to_chat_completions_payload(req)
    assert payload["model"] == "gpt-4o"
    assert payload["messages"] == [{"role": "user", "content": "Say hello"}]
    assert payload["stream"] is False
    assert "max_tokens" not in payload


def test_string_input_with_instructions():
    req = ResponsesRequest(model="gpt-4o", input="Say hello", instructions="Be concise.")
    payload = to_chat_completions_payload(req)
    assert payload["messages"][0] == {"role": "system", "content": "Be concise."}
    assert payload["messages"][1] == {"role": "user", "content": "Say hello"}


def test_array_input():
    from handlers.responses_compat import _InputItem
    req = ResponsesRequest(
        model="gpt-4o",
        input=[
            _InputItem(role="user", content="Hello"),
            _InputItem(role="assistant", content="Hi there"),
        ],
    )
    payload = to_chat_completions_payload(req)
    assert len(payload["messages"]) == 2
    assert payload["messages"][0] == {"role": "user", "content": "Hello"}
    assert payload["messages"][1] == {"role": "assistant", "content": "Hi there"}


def test_max_output_tokens_mapping():
    req = ResponsesRequest(model="gpt-4o", input="q", max_output_tokens=512)
    payload = to_chat_completions_payload(req)
    assert payload["max_tokens"] == 512


def test_temperature_mapping():
    req = ResponsesRequest(model="gpt-4o", input="q", temperature=0.7)
    payload = to_chat_completions_payload(req)
    assert payload["temperature"] == 0.7


def test_tools_pass_through():
    tools = [{"type": "function", "function": {"name": "calc"}}]
    req = ResponsesRequest(model="gpt-4o", input="q", tools=tools)
    payload = to_chat_completions_payload(req)
    assert payload["tools"] == tools


def test_empty_input_string_no_message():
    req = ResponsesRequest(model="gpt-4o", input="")
    payload = to_chat_completions_payload(req)
    assert payload["messages"] == []


# ── from_chat_completions_response ────────────────────────────────────────────


def _cc_body(text: str = "Hello!", model: str = "gpt-4o") -> dict:
    return {
        "id": "chatcmpl-abc",
        "object": "chat.completion",
        "created": 1_700_000_000,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
        },
    }


def test_basic_text_response():
    resp = from_chat_completions_response(_cc_body("Hi there"))
    assert resp["object"] == "response"
    assert resp["status"] == "completed"
    assert resp["model"] == "gpt-4o"
    output = resp["output"]
    assert len(output) == 1
    assert output[0]["type"] == "message"
    assert output[0]["role"] == "assistant"
    content = output[0]["content"]
    assert len(content) == 1
    assert content[0]["type"] == "output_text"
    assert content[0]["text"] == "Hi there"


def test_usage_renaming():
    resp = from_chat_completions_response(_cc_body())
    usage = resp["usage"]
    assert usage["input_tokens"] == 10
    assert usage["output_tokens"] == 5
    assert usage["total_tokens"] == 15


def test_response_id_generated():
    resp = from_chat_completions_response(_cc_body())
    assert resp["id"].startswith("resp_")


def test_response_id_explicit():
    resp = from_chat_completions_response(_cc_body(), response_id="resp_custom123")
    assert resp["id"] == "resp_custom123"


def test_created_at_from_body():
    body = _cc_body()
    body["created"] = 1_234_567_890
    resp = from_chat_completions_response(body)
    assert resp["created_at"] == 1_234_567_890


def test_tool_calls_in_response():
    body = {
        "id": "chatcmpl-abc",
        "created": 1_700_000_000,
        "model": "gpt-4o",
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_xyz",
                            "type": "function",
                            "function": {"name": "search", "arguments": '{"q":"hello"}'},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
    }
    resp = from_chat_completions_response(body)
    content = resp["output"][0]["content"]
    assert len(content) == 1
    assert content[0]["type"] == "tool_use"
    assert content[0]["name"] == "search"
    assert content[0]["input"] == {"q": "hello"}


def test_empty_choices():
    body = {"id": "chatcmpl-abc", "created": 1_700_000_000, "model": "gpt-4o",
            "choices": [], "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
    resp = from_chat_completions_response(body)
    assert resp["output"] == []


def test_cached_tokens_in_usage():
    body = _cc_body()
    body["usage"]["prompt_tokens_details"] = {"cached_tokens": 7}
    resp = from_chat_completions_response(body)
    assert resp["usage"]["input_token_details"]["cached_tokens"] == 7
