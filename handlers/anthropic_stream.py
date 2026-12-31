"""handlers/anthropic_stream.py — OpenAI chat-completion chunks to Anthropic stream events.

``handlers/anthropic_compat.py`` owns the HTTP side of ``POST /v1/messages``; this module
only translates. It keeps no connection and does no I/O: bytes go in, events come out.

The Anthropic format sends content blocks one after the other: a block is stopped before
the next one starts. An OpenAI stream may mix the argument fragments of parallel tool
calls. So one block is sent live, and what belongs to later blocks waits until that block
is complete, which for a tool call means that its arguments are a whole JSON object.
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

Event = tuple[str, dict[str, Any]]


@dataclass
class _Block:
    """One content block: a run of text, or one tool call."""

    kind: str  # "text" or "tool_use"
    key: Any = None  # the upstream ``index`` of a tool call
    call_id: str = ""
    name: str = ""
    index: int = -1  # position in the Anthropic message, set when the block starts
    text: str = ""  # everything received: the text, or the tool arguments
    sent: int = 0  # how much of ``text`` has been sent

    @property
    def complete(self) -> bool:
        """Whether nothing more can follow. Text ends when another block begins."""
        if self.kind == "text":
            return True
        if not self.text.rstrip().endswith("}"):
            return False  # cheap: this is asked again for every fragment that arrives
        try:
            return isinstance(json.loads(self.text), dict)
        except ValueError:
            return False


@dataclass
class AnthropicStreamTranslator:
    """State of one translated stream. ``feed`` it bytes, then ``finish`` it once."""

    started: float  # time.perf_counter() at the start of the request
    finish_reason: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    ttft_ms: int | None = None
    failed: bool = False  # the upstream answered with an error status
    whole: bool = False  # the upstream has sent the end of the reply
    _buffer: bytearray = field(default_factory=bytearray)
    _blocks: list[_Block] = field(default_factory=list)
    _live: int = 0  # position in ``_blocks`` of the block being sent
    _pinged: bool = False

    @property
    def full_text(self) -> str:
        """All text received so far, without tool arguments."""
        return "".join(b.text for b in self._blocks if b.kind == "text")

    def feed(self, data: bytes) -> list[Event]:
        """Translate every complete SSE line in *data* and what was left over before."""
        self._buffer.extend(data)
        events: list[Event] = []
        while (newline := self._buffer.find(b"\n")) != -1:
            line = bytes(self._buffer[:newline])
            del self._buffer[:newline + 1]
            if line.startswith(b"data:"):
                events.extend(self._payload(line[5:].strip()))
        return events

    def open_empty(self) -> list[Event]:
        """The opening of a stream that has no content: one text block and the ping."""
        self._blocks.append(_Block("text"))
        return self._start(self._blocks[-1])

    def finish(self) -> list[Event]:
        """Send what is still waiting and stop the last block."""
        events = [] if self._blocks else self.open_empty()
        while self._live < len(self._blocks):
            events.extend(self._send(self._blocks[self._live]))
            events.extend(self._stop())
        return events

    def _payload(self, payload: bytes) -> list[Event]:
        if payload == b"[DONE]":
            self.whole = True
            return []
        try:
            chunk = json.loads(payload)
        except ValueError:
            return []
        if not isinstance(chunk, dict):
            return []
        usage = chunk.get("usage")
        if isinstance(usage, dict):
            self.input_tokens = int(usage.get("prompt_tokens") or 0)
            self.output_tokens = int(usage.get("completion_tokens") or 0)
        events: list[Event] = []
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            self.finish_reason = choice.get("finish_reason") or self.finish_reason
            events.extend(self._delta(choice.get("delta") or {}))
        return events

    def _delta(self, delta: dict[str, Any]) -> list[Event]:
        text = delta.get("content")
        calls = [c for c in delta.get("tool_calls") or [] if isinstance(c, dict)]
        has_text = isinstance(text, str) and bool(text)
        if self.ttft_ms is None and (has_text or calls):
            self.ttft_ms = int((time.perf_counter() - self.started) * 1000)
        if has_text:
            if not self._blocks or self._blocks[-1].kind != "text":
                self._blocks.append(_Block("text"))
            self._blocks[-1].text += text
        for call in calls:
            self._add_call(call)
        return self._flush()

    def _add_call(self, call: dict[str, Any]) -> None:
        function = call.get("function") or {}
        call_id, name = str(call.get("id") or ""), str(function.get("name") or "")
        arguments = function.get("arguments")
        more = isinstance(arguments, dict) or bool(str(arguments or "").strip())
        block = self._find_call(call.get("index"), call_id, name, more)
        if block is None:
            block = _Block("tool_use", key=call.get("index"))
            self._blocks.append(block)
        block.call_id = block.call_id or call_id
        block.name = block.name or name
        if arguments is not None:
            block.text += arguments if isinstance(arguments, str) else json.dumps(arguments)

    def _find_call(self, key: Any, call_id: str, name: str, more: bool) -> _Block | None:
        """The block this fragment continues, or None when it begins a new call.

        Some servers send whole parallel calls that all carry index 0, or no index;
        there a different id, or a name without an id, marks a new call.
        """
        for block in reversed(self._blocks):
            if block.kind != "tool_use" or block.key != key:
                continue
            if call_id and block.call_id:
                if call_id == block.call_id:
                    return block
                continue
            # With an index, the same name may just accompany every fragment of one call.
            begins = key is None or name != block.name or (more and block.complete)
            return None if name and block.name and begins else block
        return None

    def _flush(self) -> list[Event]:
        """Send the live block, and move on while it is complete and another one waits."""
        events: list[Event] = []
        while self._live < len(self._blocks):
            block = self._blocks[self._live]
            if block.kind == "tool_use" and not block.name:
                break  # the start event must carry the name, so wait for it
            events.extend(self._send(block))
            if self._live == len(self._blocks) - 1 or not block.complete:
                break
            events.extend(self._stop())
        return events

    def _send(self, block: _Block) -> list[Event]:
        events = self._start(block) if block.index < 0 else []
        fresh = block.text[block.sent:]
        block.sent = len(block.text)
        if fresh:
            delta = ({"type": "text_delta", "text": fresh} if block.kind == "text"
                     else {"type": "input_json_delta", "partial_json": fresh})
            events.append(("content_block_delta",
                           {"type": "content_block_delta", "index": block.index, "delta": delta}))
        return events

    def _start(self, block: _Block) -> list[Event]:
        block.index = self._live
        content: dict[str, Any] = {"type": "text", "text": ""}
        if block.kind == "tool_use":
            content = {"type": "tool_use", "id": block.call_id or f"toolu_{uuid.uuid4().hex[:16]}",
                       "name": block.name, "input": {}}
        events: list[Event] = [("content_block_start", {
            "type": "content_block_start", "index": block.index, "content_block": content})]
        if not self._pinged:
            self._pinged = True
            events.append(("ping", {"type": "ping"}))
        return events

    def _stop(self) -> list[Event]:
        index = self._blocks[self._live].index
        self._live += 1
        return [("content_block_stop", {"type": "content_block_stop", "index": index})]
