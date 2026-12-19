from __future__ import annotations

import asyncio

import pytest

import agent.mcp_client as mc
from agent.mcp_client import MCPClient


def _client(result: dict) -> MCPClient:
    client = MCPClient("http://mcp:8008")

    async def fake_rpc(method, params=None, **_kw):
        return result

    client._rpc = fake_rpc  # type: ignore[method-assign]
    return client


def _both(result: dict) -> tuple[str, str]:
    client = _client(result)
    text = asyncio.run(client.call_tool("t", {}))
    structured = asyncio.run(client.call_tool_structured("t", {})).text
    return text, structured


def test_single_text_item_is_unchanged() -> None:
    assert _both({"content": [{"type": "text", "text": "hello"}]}) == ("hello", "hello")


def test_every_text_item_is_kept_in_order() -> None:
    # Regression: only content[0] was read, so the second item was silently lost.
    result = {"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}
    assert _both(result) == ("a\nb", "a\nb")


def test_non_text_items_are_skipped() -> None:
    result = {"content": [{"type": "image", "data": "xx"}, {"type": "text", "text": "caption"}]}
    assert _both(result) == ("caption", "caption")


def test_oversized_result_is_cut_with_a_marker(monkeypatch) -> None:
    monkeypatch.setattr(mc, "_MAX_RESULT_CHARS", 10)
    text, structured = _both({"content": [{"type": "text", "text": "x" * 25}]})
    assert text == structured == "x" * 10 + "\n…[truncated 15 chars]"


def test_result_at_the_cap_is_untouched(monkeypatch) -> None:
    monkeypatch.setattr(mc, "_MAX_RESULT_CHARS", 10)
    assert _both({"content": [{"type": "text", "text": "y" * 10}]}) == ("y" * 10, "y" * 10)


@pytest.mark.parametrize("method", ["call_tool", "call_tool_structured"])
def test_error_result_raises_with_all_text(method: str) -> None:
    client = _client({
        "isError": True,
        "content": [{"type": "text", "text": "bad"}, {"type": "text", "text": "input"}],
    })
    with pytest.raises(RuntimeError, match="bad\ninput"):
        asyncio.run(getattr(client, method)("t", {}))
