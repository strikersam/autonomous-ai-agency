"""OpenAI Responses API compatibility layer.

Accepts ``POST /v1/responses`` in the OpenAI Responses API format (the
successor to Chat Completions, adopted by Codex CLI 2026 and other clients)
and translates it to the existing Chat Completions machinery, then back.

The Responses API differs from Chat Completions in three ways that matter here:

1. **Input shape** — requests arrive as a typed ``input`` field (string or
   array of input items) rather than a ``messages`` array. An optional
   ``instructions`` field carries the system prompt.

2. **Output shape** — responses use a typed ``output`` array with
   ``output_text`` content parts rather than ``choices[0].message.content``.
   Usage fields are renamed: ``prompt_tokens`` → ``input_tokens``,
   ``completion_tokens`` → ``output_tokens``.

3. **Tool calls** — same JSON structure as Chat Completions, surfaced
   differently in the output array.

What is NOT implemented (Responses API-specific, not meaningful in a proxy):
- ``previous_response_id`` conversation threading — acknowledged in parsing
  but not acted on (we are stateless).
- Server-side response storage (``store: true/false``) — always treated as
  ``store: false``.
- Background mode / async polling.

Streaming is accepted (``stream: true``) and forwarded; the SSE stream
returned matches the Responses API event names rather than the Chat
Completions ``data: {...}`` format.

Rule 10: auth is enforced by the proxy before this handler is called.
Rule 11: request body validated with Pydantic v2 before use.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, model_validator

log = logging.getLogger("responses-compat")

# ── Request model ─────────────────────────────────────────────────────────────


class _InputTextPart(BaseModel):
    type: str = "input_text"
    text: str = ""


class _OutputTextPart(BaseModel):
    type: str = "output_text"
    text: str = ""


class _InputItem(BaseModel):
    """One turn in the ``input`` array."""
    type: str = "message"
    role: str = "user"
    content: str | list[dict[str, Any]] = ""


class ResponsesRequest(BaseModel):
    """OpenAI Responses API request body (the subset this proxy handles)."""

    model: str = Field(..., min_length=1, max_length=200)
    input: str | list[_InputItem | dict[str, Any]] = ""
    instructions: str | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    temperature: float | None = None
    max_output_tokens: int | None = None
    stream: bool = False
    # Acknowledged but not acted on:
    previous_response_id: str | None = None
    store: bool = True
    metadata: dict[str, Any] | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce_input(cls, data: Any) -> Any:
        if isinstance(data, dict) and not data.get("input"):
            data["input"] = data.get("input") or ""
        return data


# ── Conversion: Responses API → Chat Completions ─────────────────────────────


def _extract_text(content: str | list[dict[str, Any]]) -> str:
    """Flatten a Responses API content array to a plain string."""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for part in content:
        if isinstance(part, dict) and part.get("type") in (
            "input_text",
            "output_text",
            "text",
        ):
            parts.append(str(part.get("text") or ""))
    return "".join(parts)


def to_chat_completions_payload(req: ResponsesRequest) -> dict[str, Any]:
    """Convert a :class:`ResponsesRequest` to a Chat Completions payload dict.

    Returns a dict suitable for passing directly to the ProviderManager's
    ``route_chat_completion()`` or the proxy's ``/v1/chat/completions`` handler.
    """
    messages: list[dict[str, Any]] = []

    if req.instructions:
        messages.append({"role": "system", "content": req.instructions})

    raw_input = req.input
    if isinstance(raw_input, str):
        if raw_input:
            messages.append({"role": "user", "content": raw_input})
    else:
        for item in raw_input:
            item_dict = item if isinstance(item, dict) else item.model_dump()
            role = str(item_dict.get("role") or "user")
            content = item_dict.get("content") or ""
            messages.append({"role": role, "content": _extract_text(content)})

    payload: dict[str, Any] = {
        "model": req.model,
        "messages": messages,
        "stream": req.stream,
    }
    if req.temperature is not None:
        payload["temperature"] = req.temperature
    if req.max_output_tokens is not None:
        payload["max_tokens"] = req.max_output_tokens
    if req.tools:
        payload["tools"] = req.tools
    if req.tool_choice is not None:
        payload["tool_choice"] = req.tool_choice
    return payload


# ── Conversion: Chat Completions → Responses API ─────────────────────────────


def from_chat_completions_response(
    cc_body: dict[str, Any],
    response_id: str | None = None,
) -> dict[str, Any]:
    """Convert a Chat Completions response body to Responses API format.

    ``cc_body`` is the parsed JSON of a ``/v1/chat/completions`` response.
    ``response_id`` is a caller-supplied ``resp_<id>`` string; generated here
    when absent.
    """
    rid = response_id or f"resp_{uuid.uuid4().hex[:20]}"
    created_at = int(cc_body.get("created") or time.time())
    model = str(cc_body.get("model") or "")

    choices = cc_body.get("choices") or []
    output: list[dict[str, Any]] = []
    if choices:
        choice = choices[0]
        msg = choice.get("message") or {}
        role = str(msg.get("role") or "assistant")
        content_parts: list[dict[str, Any]] = []

        raw_content = msg.get("content")
        if raw_content:
            content_parts.append({"type": "output_text", "text": str(raw_content)})

        tool_calls = msg.get("tool_calls")
        if tool_calls:
            for tc in tool_calls:
                content_parts.append({
                    "type": "tool_use",
                    "id": tc.get("id") or f"call_{uuid.uuid4().hex[:20]}",
                    "name": (tc.get("function") or {}).get("name") or "",
                    "input": _safe_json_loads(
                        (tc.get("function") or {}).get("arguments") or "{}"
                    ),
                })

        output.append({
            "type": "message",
            "id": f"msg_{uuid.uuid4().hex[:20]}",
            "role": role,
            "content": content_parts,
            "status": "completed",
        })

    usage_raw = cc_body.get("usage") or {}
    usage = {
        "input_tokens": int(usage_raw.get("prompt_tokens") or 0),
        "output_tokens": int(usage_raw.get("completion_tokens") or 0),
        "total_tokens": int(usage_raw.get("total_tokens") or 0),
    }
    cached = usage_raw.get("prompt_tokens_details", {}) or {}
    if cached.get("cached_tokens"):
        usage["input_token_details"] = {"cached_tokens": int(cached["cached_tokens"])}

    return {
        "id": rid,
        "object": "response",
        "created_at": created_at,
        "model": model,
        "status": "completed",
        "output": output,
        "usage": usage,
    }


# ── Streaming helpers ─────────────────────────────────────────────────────────


def _safe_json_loads(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text


async def _stream_response_events(
    response_id: str,
    model: str,
    cc_stream: Any,
) -> Any:
    """Translate a Chat Completions SSE stream into Responses API SSE events.

    Yields ``data: <json>`` lines followed by ``data: [DONE]``.
    """
    created_at = int(time.time())
    msg_id = f"msg_{uuid.uuid4().hex[:20]}"

    yield _sse({"type": "response.created", "response": {
        "id": response_id,
        "object": "response",
        "created_at": created_at,
        "model": model,
        "status": "in_progress",
        "output": [],
    }})
    yield _sse({"type": "response.output_item.added", "output_index": 0, "item": {
        "type": "message",
        "id": msg_id,
        "role": "assistant",
        "content": [],
        "status": "in_progress",
    }})
    yield _sse({"type": "response.content_part.added", "output_index": 0, "content_index": 0,
                "part": {"type": "output_text", "text": ""}})

    full_text = ""
    async for line in cc_stream:
        if not isinstance(line, bytes):
            line = line.encode()
        text = line.decode("utf-8", errors="replace").strip()
        if not text or text == "data: [DONE]":
            continue
        if text.startswith("data: "):
            chunk_str = text[6:]
            try:
                chunk = json.loads(chunk_str)
            except (ValueError, TypeError):
                continue
            delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
            content_delta = delta.get("content") or ""
            if content_delta:
                full_text += content_delta
                yield _sse({
                    "type": "response.content_part.delta",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": {"type": "output_text_delta", "text": content_delta},
                })

    yield _sse({"type": "response.content_part.done", "output_index": 0,
                "content_index": 0,
                "part": {"type": "output_text", "text": full_text}})
    yield _sse({"type": "response.output_item.done", "output_index": 0, "item": {
        "type": "message", "id": msg_id, "role": "assistant",
        "content": [{"type": "output_text", "text": full_text}],
        "status": "completed",
    }})
    yield _sse({"type": "response.completed", "response": {
        "id": response_id,
        "object": "response",
        "created_at": created_at,
        "model": model,
        "status": "completed",
        "output": [{
            "type": "message", "id": msg_id, "role": "assistant",
            "content": [{"type": "output_text", "text": full_text}],
            "status": "completed",
        }],
    }})
    yield b"data: [DONE]\n\n"


def _sse(obj: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(obj, separators=(',', ':'))}\n\n".encode()


# ── Main handler ──────────────────────────────────────────────────────────────


async def handle_responses_api(
    req: ResponsesRequest,
    *,
    ollama_base: str,
    email: str | None,
    department: str | None,
    key_id: str | None,
) -> JSONResponse | StreamingResponse:
    """Route a Responses API call through the existing Chat Completions machinery.

    This is the single entry point called from the proxy's ``/v1/responses``
    endpoint. It converts the request, forwards it, and converts the response.
    """
    payload = to_chat_completions_payload(req)
    response_id = f"resp_{uuid.uuid4().hex[:20]}"

    try:
        from packages.ai.router import ProviderManager
        manager: ProviderManager = ProviderManager.get_instance()
    except Exception:
        log.exception("responses_compat: could not get ProviderManager")
        raise HTTPException(status_code=503, detail="Routing unavailable")

    try:
        result = await manager.route_chat_completion(
            payload=payload,
            user_email=email,
            department=department,
            key_id=key_id,
        )
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("responses_compat: provider call failed")
        raise HTTPException(status_code=502, detail="Provider error") from exc

    if req.stream:
        return StreamingResponse(
            _stream_response_events(response_id, req.model, result),
            media_type="text/event-stream",
            headers={
                "X-Accel-Buffering": "no",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
            },
        )

    try:
        cc_body = result if isinstance(result, dict) else result.json()
    except Exception:
        log.exception("responses_compat: could not parse provider response")
        raise HTTPException(status_code=502, detail="Invalid provider response")

    body = from_chat_completions_response(cc_body, response_id=response_id)
    return JSONResponse(
        content=body,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        },
    )
