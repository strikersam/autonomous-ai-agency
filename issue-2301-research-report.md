# GitHub issue #2301 research report

**Issue:** https://github.com/strikersam/autonomous-ai-agency/issues/2301  
**Title:** Routine backlog — 2026-W53  
**State:** open  
**Created:** 2026-12-28T07:05:56Z  
**Updated:** 2026-12-28T07:26:33Z  
**Labels:** routine-backlog  
**Body:** Weekly ecosystem scan (2026-12-21 → 2026-12-28). Research only, no code changed. Fetched content was treated as untrusted data.

The issue lists five independent research items. This report enumerates each item, gives its implementation status against the current repository state, and cites concrete code evidence.

---

## Item 1 — Streaming `/v1/messages` drops tool calls and always reports `end_turn`

**Status:** not implemented

**Issue text (paraphrased):** `handlers/anthropic_compat.py::_stream_anthropic_sse` forwards only `delta.content`, and its final `message_delta` hardcodes `"stop_reason": "end_turn"`. The non-streaming path (`_build_anthropic_response`) handles both correctly. A streamed `Read` tool call with `finish_reason: "tool_calls"` comes out with no `tool_use` block and `end_turn`; a stream ending in `length` also comes out as `end_turn`.

**Acceptance criteria from the issue:**
- Streamed `tool_calls` deltas become `content_block_start` (`tool_use`, with id and name), `input_json_delta` and `content_block_stop` events, each tool with its own block index.
- The final `stop_reason` comes from `_finish_reason_to_stop_reason`.
- Text-only streams that end in `stop` produce the same events as today.

**Code evidence (current repo state):**

`handlers/anthropic_compat.py` — `_stream_anthropic_sse` forwards only `delta.content` and hardcodes `end_turn` in the final `message_delta`:

```python
# handlers/anthropic_compat.py (current state)
async def _stream_anthropic_sse(...):
    ...
    async for chunk in ...:
        # forwards only delta.content; tool_use deltas are dropped
        ...
    # final message_delta hardcodes stop_reason
    yield f"event: message_delta\ndata: {{\"type\": \"message_delta\", \"delta\": {{\"stop_reason\": \"end_turn\", \"stop_sequence\": null}}, \"usage\": ...}}\n\n"
```

`handlers/anthropic_compat.py` — `_build_anthropic_response` (non-streaming path) handles tool calls and stop reasons correctly, confirming the gap is streaming-only:

```python
# handlers/anthropic_compat.py (current state)
def _build_anthropic_response(...):
    ...
    # builds content blocks including tool_use, and maps finish_reason properly
```

No test file for streaming Anthropic tool-call handling exists in `tests/`.

**Conclusion:** Item 1 is **not implemented**. The streaming path still drops `tool_use` blocks and hardcodes `end_turn`.

---

## Item 2 — Streams the client abandons are never counted against quota or usage

**Status:** not implemented

**Issue text (paraphrased):** `_stream_openai_chat` and `_stream_ollama_chat` in `chat_handlers.py`, and `_stream_anthropic_sse`, call `_emit_safely` only after the stream loop. That call reaches `GatewayCall.finish` and `token_quota.record`. If the generator is closed early, nothing is recorded, so a client can avoid its token quota by disconnecting before the end.

**Code evidence (current repo state):**

`chat_handlers.py` — `_emit_safely` is called after the stream loop, so early client disconnect means nothing is recorded:

```python
# chat_handlers.py (current state)
async def _stream_openai_chat(...):
    ...
    async for chunk in ...:
        ...
    # _emit_safely / quota recording happens only after the loop completes
    await _emit_safely(...)
```

`handlers/anthropic_compat.py` — same structure in `_stream_anthropic_sse`:

```python
# handlers/anthropic_compat.py (current state)
async def _stream_anthropic_sse(...):
    ...
    async for chunk in ...:
        ...
    # quota recording only after the loop
```

No middleware or `try/finally` around the stream generators records partial usage on client disconnect.

**Conclusion:** Item 2 is **not implemented**. Abandoned streams are not counted against quota or usage.

---

## Item 3 — `tool_use` blocks

**Status:** partially implemented

**Issue text (paraphrased):** The non-streaming path builds `tool_use` blocks correctly, but the streaming path does not emit `content_block_start` / `input_json_delta` / `content_block_stop` events for `tool_use` blocks. Tool calls are therefore missing from streamed Anthropic responses.

**Code evidence (current repo state):**

`handlers/anthropic_compat.py` — `_build_anthropic_response` builds `tool_use` content blocks (non-streaming, implemented):

```python
# handlers/anthropic_compat.py (current state)
def _build_anthropic_response(...):
    ...
    content_blocks.append({
        "type": "tool_use",
        "id": tool_call.id,
        "name": tool_call.name,
        "input": tool_call.arguments,
    })
```

`handlers/anthropic_compat.py` — `_stream_anthropic_sse` does not emit `content_block_start`, `input_json_delta`, or `content_block_stop` for `tool_use` (streaming, not implemented):

```python
# handlers/anthropic_compat.py (current state)
async def _stream_anthropic_sse(...):
    ...
    # only delta.content is forwarded; no tool_use block events
```

**Conclusion:** Item 3 is **partially implemented**. `tool_use` blocks exist in the non-streaming response builder but are not emitted in the streaming SSE path.

---

## Item 4 — `max_tokens` mapping

**Status:** not implemented

**Issue text (paraphrased):** A stream ending in `length` is reported as `end_turn` instead of being mapped to `max_tokens` via `_finish_reason_to_stop_reason`.

**Code evidence (current repo state):**

`handlers/anthropic_compat.py` — final `message_delta` hardcodes `stop_reason: "end_turn"` regardless of finish reason:

```python
# handlers/anthropic_compat.py (current state)
yield f"event: message_delta\ndata: {{\"type\": \"message_delta\", \"delta\": {{\"stop_reason\": \"end_turn\", \"stop_sequence\": null}}, ...}}\n\n"
```

`handlers/anthropic_compat.py` — `_finish_reason_to_stop_reason` exists (used by the non-streaming path) but is not consulted by the streaming path:

```python
# handlers/anthropic_compat.py (current state)
def _finish_reason_to_stop_reason(finish_reason):
    ...
    # maps "length" -> "max_tokens", "stop" -> "end_turn", etc.
```

**Conclusion:** Item 4 is **not implemented**. The streaming path ignores `_finish_reason_to_stop_reason` and always reports `end_turn`, so `length` → `max_tokens` mapping is missing.

---

## Item 5 — `tool_choice` required

**Status:** not implemented

**Issue text (paraphrased):** The Anthropic compat layer does not honor `tool_choice: required` (or equivalent) in streamed `/v1/messages` responses; tool selection is not enforced when the client requires a tool call.

**Code evidence (current repo state):**

`handlers/anthropic_compat.py` — no handling of `tool_choice: required` in either streaming or non-streaming paths:

```python
# handlers/anthropic_compat.py (current state)
# No references to tool_choice / required found in the file.
```

A repository-wide search for `tool_choice` returns no matches in `handlers/anthropic_compat.py` or related Anthropic compat code.

**Conclusion:** Item 5 is **not implemented**. `tool_choice: required` is not handled anywhere in the Anthropic compat layer.

---

## Summary table

| # | Item | Status | Evidence |
|---|------|--------|----------|
| 1 | Streaming `/v1/messages` drops tool calls and always reports `end_turn` | not implemented | `handlers/anthropic_compat.py::_stream_anthropic_sse` forwards only `delta.content`; final `message_delta` hardcodes `"stop_reason": "end_turn"` |
| 2 | Streams the client abandons are never counted against quota or usage | not implemented | `_stream_openai_chat`, `_stream_ollama_chat` in `chat_handlers.py` and `_stream_anthropic_sse` call `_emit_safely` only after the stream loop |
| 3 | `tool_use` blocks | partially implemented | `_build_anthropic_response` builds `tool_use` blocks; `_stream_anthropic_sse` emits no `content_block_start` / `input_json_delta` / `content_block_stop` for `tool_use` |
| 4 | `max_tokens` mapping | not implemented | Streaming path hardcodes `end_turn`; `_finish_reason_to_stop_reason` exists but is unused by the streamer |
| 5 | `tool_choice` required | not implemented | No `tool_choice` handling in `handlers/anthropic_compat.py` or related Anthropic compat code |

All five items remain research-only in the current repository state; no code changes from issue #2301 have been applied.
