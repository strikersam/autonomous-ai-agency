"""Turn OpenAI chat-completion stream deltas into Anthropic content block events.

Used by the streaming path of ``handlers/anthropic_compat.py``.

Anthropic streams one content block at a time: a block is closed before the next
one starts. OpenAI upstreams may interleave the argument fragments of parallel
tool calls, so only the first call is streamed live; what arrives for later calls
(and any text after a tool call) is held back until the upstream is done.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any


def _as_str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def sse_event(event_type: str, data: dict[str, Any]) -> bytes:
    """Encode one Anthropic server-sent event."""
    return (
        f"event: {event_type}\n"
        f"data: {json.dumps(data, separators=(',', ':'))}\n\n"
    ).encode("utf-8")


@dataclass
class _ToolCall:
    upstream_index: Any
    id: str = ""
    name: str = ""
    pending: list[str] = field(default_factory=list)  # fragments not yet sent


class AnthropicBlockStream:
    """Tracks the open content block and emits the events for each delta."""

    def __init__(self) -> None:
        self.finish_reason: str | None = None
        self.output_chars = 0
        self._text_parts: list[str] = []
        self._late_text: list[str] = []
        self._tools: list[_ToolCall] = []
        self._block_index = -1
        self._text_open = False
        self._live_tool_started = False

    @property
    def text(self) -> str:
        """All text of the reply so far."""
        return "".join(self._text_parts)

    def open_text(self) -> list[bytes]:
        """Start a text block, unless one is open. The first is followed by a ping."""
        if self._text_open:
            return []
        self._text_open = True
        events = [self._start({"type": "text", "text": ""})]
        if self._block_index == 0:
            events.append(sse_event("ping", {"type": "ping"}))
        return events

    def feed(self, choice: dict[str, Any]) -> list[bytes]:
        """Return the events for one entry of an upstream chunk's ``choices``."""
        self.finish_reason = _as_str(choice.get("finish_reason")) or self.finish_reason
        delta = choice.get("delta") or {}
        events: list[bytes] = []
        text = _as_str(delta.get("content"))
        if text:
            events += self._feed_text(text)
        calls = delta.get("tool_calls")
        for call in calls if isinstance(calls, list) else []:
            if isinstance(call, dict):
                events += self._feed_tool(call)
        return events

    def close(self) -> list[bytes]:
        """Close the open block and send everything that was held back."""
        events: list[bytes] = []
        tools = self._named_tools()
        for position, tool in enumerate(tools):
            if position > 0 or not self._live_tool_started:
                events += self._start_tool(tool)
            events += self._send_arguments(tool)
            events.append(self._stop())
        if self._late_text:
            events += self.open_text()
            events.append(self._text_delta("".join(self._late_text)))
        elif not tools:
            events += self.open_text()  # an empty reply still has one text block
        if self._text_open:
            events.append(self._stop())
            self._text_open = False
        return events

    def final_finish_reason(self) -> str | None:
        """The upstream finish reason; some servers say ``stop`` after tool calls."""
        if self._named_tools() and self.finish_reason in (None, "stop"):
            return "tool_calls"
        return self.finish_reason

    # ── internals ─────────────────────────────────────────────────────────────

    def _named_tools(self) -> list[_ToolCall]:
        """A call that never got a name cannot be run, so it is not reported."""
        return [tool for tool in self._tools if tool.name]

    def _feed_text(self, text: str) -> list[bytes]:
        self._text_parts.append(text)
        self.output_chars += len(text)
        if self._tools:
            self._late_text.append(text)
            return []
        return [*self.open_text(), self._text_delta(text)]

    def _feed_tool(self, call: dict[str, Any]) -> list[bytes]:
        function = call.get("function")
        function = function if isinstance(function, dict) else {}
        call_id, name = _as_str(call.get("id")), _as_str(function.get("name"))
        arguments = _as_str(function.get("arguments"))
        if not (call_id or name or arguments):
            return []
        tool = self._find_tool(call.get("index"), call_id, name)
        tool.id = tool.id or call_id
        tool.name = tool.name or name
        if arguments:
            tool.pending.append(arguments)
            self.output_chars += len(arguments)
        # The start event carries the name, so nothing can be sent before it.
        if tool is not self._tools[0] or not tool.name:
            return []
        events: list[bytes] = []
        if not self._live_tool_started:
            events += self._start_tool(tool)
            self._live_tool_started = True
        return events + self._send_arguments(tool)

    def _find_tool(self, index: Any, call_id: str, name: str) -> _ToolCall:
        for tool in reversed(self._tools):
            if index is not None and tool.upstream_index != index:
                continue
            # Some servers give every parallel call index 0, or no index at all;
            # a new id together with a name marks a new call there.
            if name and call_id and tool.id and call_id != tool.id:
                break
            return tool
        if self._tools and not (call_id or name) and self._tools[-1].upstream_index is None:
            return self._tools[-1]  # its first fragment came without an index
        self._tools.append(_ToolCall(upstream_index=index))
        return self._tools[-1]

    def _start_tool(self, tool: _ToolCall) -> list[bytes]:
        events: list[bytes] = []
        if self._text_open:
            events.append(self._stop())
            self._text_open = False
        tool.id = tool.id or f"toolu_{uuid.uuid4().hex[:16]}"
        events.append(self._start(
            {"type": "tool_use", "id": tool.id, "name": tool.name, "input": {}},
        ))
        return events

    def _send_arguments(self, tool: _ToolCall) -> list[bytes]:
        fragment = "".join(tool.pending)
        tool.pending.clear()
        if not fragment:
            return []
        return [self._delta({"type": "input_json_delta", "partial_json": fragment})]

    def _start(self, content_block: dict[str, Any]) -> bytes:
        self._block_index += 1
        return sse_event("content_block_start", {
            "type": "content_block_start",
            "index": self._block_index,
            "content_block": content_block,
        })

    def _text_delta(self, text: str) -> bytes:
        return self._delta({"type": "text_delta", "text": text})

    def _delta(self, delta: dict[str, Any]) -> bytes:
        return sse_event("content_block_delta", {
            "type": "content_block_delta", "index": self._block_index, "delta": delta,
        })

    def _stop(self) -> bytes:
        return sse_event("content_block_stop", {
            "type": "content_block_stop", "index": self._block_index,
        })
