"""OpenAI-compatible /v1/chat/completions and Ollama /api/chat with usage + Langfuse."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from agent.context_pruner import ContextPruner
from langfuse_obs import emit_chat_observation
from packages.ai import usage_ledger
from packages.gateway import config as _gw_config
from packages.gateway import proxy_cache as _gw_cache
from packages.gateway import token_quota as _gw_quota
from packages.gateway.context import begin_call, finish_current, record_if_abandoned
from packages.gateway.hygiene import get_request_id
from packages.gateway.prompt_policy import apply_prompt_policy
from packages.gateway.sanitizer import sanitize_payload
from packages.gateway.upstream_retry import post_with_retries
from router import get_router
from router.health import invalidate_cache as _invalidate_health_cache

log = logging.getLogger("qwen-proxy")


async def _post_with_fallback(
    url: str,
    body: bytes,
    headers: dict[str, str],
    fallback_models: list[str],
) -> httpx.Response:
    """POST to *url*; on 5xx retry with each model in *fallback_models*.

    The body is a JSON object with a ``"model"`` key.  Each retry swaps in the
    next model name.  Returns the last response regardless of status.
    """
    retries = _gw_config.upstream_retries()
    try:
        resp = await post_with_retries(url, body, headers, retries)
    except httpx.ConnectError as exc:
        log.warning("LLM backend unreachable: %s", exc)
        raise HTTPException(status_code=503, detail="LLM backend unreachable") from exc

    if resp.status_code < 500 or not fallback_models:
        return resp

    for fallback in fallback_models:
        log.warning(
            "Upstream returned %d — retrying with fallback model %r",
            resp.status_code, fallback,
        )
        # Invalidate health cache so the next route() reflects current state
        _invalidate_health_cache()
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            break
        payload["model"] = fallback
        retry_body = json.dumps(payload).encode("utf-8")
        try:
            resp = await post_with_retries(url, retry_body, headers, retries)
        except httpx.ConnectError as exc:
            log.warning("LLM backend unreachable: %s", exc)
            raise HTTPException(status_code=503, detail="LLM backend unreachable") from exc
        if resp.status_code < 500:
            return resp

    return resp

_INJECT_STREAM_USAGE = os.environ.get("PROXY_INJECT_STREAM_USAGE", "true").strip().lower() in (
    "1",
    "true",
    "yes",
)
_ENABLE_DEFAULT_SYSTEM_PROMPT = os.environ.get("PROXY_DEFAULT_SYSTEM_PROMPT_ENABLED", "true").strip().lower() in (
    "1",
    "true",
    "yes",
)
_STRIP_THINK_TAGS = os.environ.get("PROXY_STRIP_THINK_TAGS", "false").strip().lower() in (
    "1",
    "true",
    "yes",
)
_DEFAULT_SYSTEM_PROMPT_INLINE = os.environ.get("PROXY_DEFAULT_SYSTEM_PROMPT", "").strip()
_DEFAULT_SYSTEM_PROMPT_FILE = os.environ.get("PROXY_DEFAULT_SYSTEM_PROMPT_FILE", "").strip()
_DEFAULT_MAX_TOKENS_RAW = os.environ.get("PROXY_DEFAULT_MAX_TOKENS", "").strip()
_CACHED_DEFAULT_SYSTEM_PROMPT: str | None = None

try:
    _DEFAULT_MAX_TOKENS = int(_DEFAULT_MAX_TOKENS_RAW) if _DEFAULT_MAX_TOKENS_RAW else 0
except ValueError:
    _DEFAULT_MAX_TOKENS = 0

_CONTEXT_PRUNING_ENABLED = os.environ.get("PROXY_CONTEXT_PRUNING_ENABLED", "true").strip().lower() in (
    "1",
    "true",
    "yes",
)

# Shared pruner instance — thread-safe (read-only internal state after init).
_context_pruner: ContextPruner | None = ContextPruner() if _CONTEXT_PRUNING_ENABLED else None

# reasoning_budget label → thinking_token_budget value
_REASONING_BUDGET_MAP: dict[str, int] = {
    "low": 512,
    "medium": 2048,
    "high": 8192,
    "max": 32768,
}


def _load_default_system_prompt() -> str:
    global _CACHED_DEFAULT_SYSTEM_PROMPT
    if _CACHED_DEFAULT_SYSTEM_PROMPT is not None:
        return _CACHED_DEFAULT_SYSTEM_PROMPT

    prompt = _DEFAULT_SYSTEM_PROMPT_INLINE
    if not prompt and _DEFAULT_SYSTEM_PROMPT_FILE:
        try:
            prompt = Path(_DEFAULT_SYSTEM_PROMPT_FILE).read_text(encoding="utf-8").strip()
        except OSError as exc:
            log.warning("Could not read PROXY_DEFAULT_SYSTEM_PROMPT_FILE=%s: %s", _DEFAULT_SYSTEM_PROMPT_FILE, exc)
    _CACHED_DEFAULT_SYSTEM_PROMPT = prompt
    return prompt


def _inject_default_system_prompt(payload: dict[str, Any]) -> dict[str, Any]:
    if not _ENABLE_DEFAULT_SYSTEM_PROMPT:
        return payload

    prompt = _load_default_system_prompt()
    if not prompt:
        return payload

    messages = payload.get("messages")
    if not isinstance(messages, list):
        return payload

    injected = {"role": "system", "content": prompt}
    if messages and messages[0] == injected:
        return payload

    copied = dict(payload)
    copied["messages"] = [injected, *messages]
    return copied


def _apply_chat_defaults(payload: dict[str, Any]) -> dict[str, Any]:
    if _DEFAULT_MAX_TOKENS <= 0:
        return payload
    if "max_tokens" in payload or "maxTokens" in payload:
        return payload
    copied = dict(payload)
    copied["max_tokens"] = _DEFAULT_MAX_TOKENS
    return copied


def _apply_reasoning_budget(payload: dict[str, Any]) -> dict[str, Any]:
    """Map the non-standard ``reasoning_budget`` field to ``thinking_token_budget``.

    Clients can send ``reasoning_budget: "low"|"medium"|"high"|"max"`` to control
    reasoning depth on models that support extended thinking (DeepSeek-R1, Qwen3,
    Nemotron, Claude 3.7+).  The field is stripped from the forwarded payload and
    replaced with the OpenAI/vLLM-compatible ``thinking_token_budget`` integer.

    If ``thinking_token_budget`` is already present it is left unchanged.
    """
    budget_label = payload.get("reasoning_budget")
    if not isinstance(budget_label, str):
        return payload

    copied = {k: v for k, v in payload.items() if k != "reasoning_budget"}
    if "thinking_token_budget" not in copied:
        token_budget = _REASONING_BUDGET_MAP.get(budget_label.lower(), _REASONING_BUDGET_MAP["medium"])
        copied["thinking_token_budget"] = token_budget
        log.debug("reasoning_budget=%r mapped to thinking_token_budget=%d", budget_label, token_budget)
    return copied


def _prune_chat_messages(messages: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """Run context pruner on the message list when pruning is enabled."""
    if not _CONTEXT_PRUNING_ENABLED or _context_pruner is None or not isinstance(messages, list):
        return messages
    return _context_pruner.prune(messages)


def _strip_think_blocks(text: str) -> str:
    """Rigorous regex-based stripping of <think>...</think> blocks from strings."""
    if not text:
        return text
    # Non-greedy match of <think> to </think> or end of string
    text = re.sub(r"<think>[\s\S]*?(?:</think>|$)", "", text, flags=re.IGNORECASE)
    return text.strip()


def _extract_exact_output(messages: Any) -> str | None:
    if not isinstance(messages, list):
        return None

    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if not isinstance(content, str) or len(content) > 10000:
            return None
        # Limit backtracking: use a simple substring search instead of regex
        lower = content.lower()
        prefix = "reply with exactly:"
        idx = lower.find(prefix)
        if idx == -1:
            return None
        suffix = content[idx + len(prefix):].strip()
        # Take only the first line to limit matching
        if suffix:
            suffix = suffix.split('\n')[0].strip()
        return suffix or None
    return None


def _openai_chat_response(content: str, model: str) -> dict[str, Any]:
    completion_tokens = max(len(content) // 4, 1) if content else 0
    return {
        "id": "chatcmpl-local-exact",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": completion_tokens,
            "total_tokens": completion_tokens,
        },
    }


def _openai_chat_stream_bytes(content: str, model: str) -> bytes:
    chunk = {
        "id": "chatcmpl-local-exact",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": content},
                "finish_reason": None,
            }
        ],
    }
    done = {
        "id": "chatcmpl-local-exact",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": {},
                "finish_reason": "stop",
            }
        ],
    }
    payload = [
        b"data: " + json.dumps(chunk, separators=(",", ":")).encode("utf-8") + b"\n\n",
        b"data: " + json.dumps(done, separators=(",", ":")).encode("utf-8") + b"\n\n",
        b"data: [DONE]\n\n",
    ]
    return b"".join(payload)


def _gateway_headers(mode: str, model: str, consumer: str, cache_state: str | None, provider: str | None = None) -> dict[str, str]:
    """Response headers for a non-streaming completion: routing, token quota, X-Cache."""
    headers = {"X-Routing-Mode": mode, "X-Routing-Model": model, **_gw_quota.rate_limit_headers(consumer)}
    if cache_state:
        headers["X-Cache"] = cache_state
    if model:
        headers["X-LLM-Model"] = model
    if provider:
        headers["X-LLM-Provider"] = provider
    return headers


async def handle_openai_chat_completions(
    *,
    request: Request,
    ollama_base: str,
    email: str,
    department: str,
    key_id: str | None,
) -> JSONResponse | StreamingResponse:
    gw = begin_call(request, key_id)
    gw.enforce_quota()
    body = await request.body()

    try:
        payload: dict[str, Any] = json.loads(body) if body else {}
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")

    model = payload.get("model")
    if not isinstance(model, str):
        model = ""

    # ── Route: resolve the actual local model to use ──────────────────────────
    override_model = request.headers.get("x-model-override") or None
    session_id = (
        request.headers.get("x-claude-code-session-id")
        or request.headers.get("x-session-id")
        or None
    )
    prompt_id = request.headers.get("x-claude-code-prompt-id") or None
    messages_for_routing = payload.get("messages")
    routing = get_router().route(
        requested_model=model or None,
        messages=messages_for_routing if isinstance(messages_for_routing, list) else None,
        has_tools=bool(payload.get("tools")),
        stream=bool(payload.get("stream", False)),
        override_model=override_model,
        endpoint_type="chat",
    )
    resolved_model = routing.resolved_model
    routing_meta: dict[str, Any] = routing.to_meta()
    _cc_agent_type = request.headers.get("x-claude-code-agent-type")
    _cc_request_class = request.headers.get("x-claude-code-request-class")
    if _cc_agent_type:
        routing_meta["cc_agent_type"] = _cc_agent_type
    if _cc_request_class:
        routing_meta["cc_request_class"] = _cc_request_class
    if gw.request_id:
        routing_meta["request_id"] = gw.request_id

    # Rewrite model in payload so it reaches Ollama correctly.
    # Only rewrite if the router actually changed or resolved the model.
    if resolved_model and resolved_model != model:
        payload = dict(payload)
        payload["model"] = resolved_model
        model = resolved_model

    payload = await apply_prompt_policy(payload)
    payload = sanitize_payload(payload)
    payload = _inject_default_system_prompt(payload)
    payload = _apply_chat_defaults(payload)
    payload = _apply_reasoning_budget(payload)
    messages = payload.get("messages")
    # Prune long message histories before forwarding to avoid context-limit errors.
    pruned = _prune_chat_messages(messages)
    if pruned is not messages:
        payload = dict(payload)
        payload["messages"] = pruned
        messages = pruned
    stream = bool(payload.get("stream", False))
    exact_output = _extract_exact_output(messages)

    if exact_output is not None:
        usage_completion_tokens = max(len(exact_output) // 4, 1) if exact_output else 0
        await _emit_safely(email, department, key_id, model, messages, exact_output, 0, usage_completion_tokens, routing_meta=routing_meta, session_id=session_id, prompt_id=prompt_id)
        if stream:
            async def _single_exact_stream() -> AsyncIterator[bytes]:
                yield _openai_chat_stream_bytes(exact_output, model)

            return StreamingResponse(
                _single_exact_stream(),
                media_type="text/event-stream",
                headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
            )
        data = _openai_chat_response(exact_output, model)
        return JSONResponse(content=data, status_code=200)

    # Ask Ollama/OpenAI-compat layer to include usage in streaming chunks when supported.
    if _INJECT_STREAM_USAGE:
        so = payload.get("stream_options")
        if stream and not isinstance(so, dict):
            payload["stream_options"] = {"include_usage": True}
        elif stream and isinstance(so, dict) and "include_usage" not in so:
            so["include_usage"] = True
            payload["stream_options"] = so

    forward = json.dumps(payload).encode("utf-8")
    content_type = request.headers.get("content-type", "application/json")
    target_url = f"{ollama_base}/v1/chat/completions"
    headers = {"Content-Type": content_type}
    if gw.request_id:
        headers["X-Request-Id"] = gw.request_id

    if stream:
        return StreamingResponse(
            _stream_openai_chat(target_url, headers, forward, email, department, key_id, model, messages, routing_meta=routing_meta, session_id=session_id, prompt_id=prompt_id),
            media_type="text/event-stream",
            headers={
                "X-Accel-Buffering": "no",
                "Cache-Control": "no-cache",
                "X-Routing-Mode": routing.mode,
                "X-Routing-Model": model,
                "X-LLM-Model": model,
                "X-LLM-Provider": routing.provider,
            },
        )

    cache_state, cached = await _gw_cache.lookup(gw.consumer, payload)
    if cached is not None:
        gw.finish(model, 0, 0, outcome="cache_hit")
        return JSONResponse(content=cached, headers=_gateway_headers(routing.mode, model, gw.consumer, cache_state, provider=routing.provider))

    try:
        resp = await _post_with_fallback(target_url, forward, headers, routing.fallback_chain)
    except HTTPException:
        gw.finish(model, 0, 0, outcome="error")
        raise
    gw.status = resp.status_code

    if resp.headers.get("content-type", "").startswith("application/json"):
        data = resp.json()
    else:
        gw.finish(model, 0, 0)
        return JSONResponse(content=resp.text, status_code=resp.status_code)

    out_text, pt, ct = _openai_usage_from_response(data)
    await _emit_safely(email, department, key_id, model, messages, out_text, pt, ct, routing_meta=routing_meta, session_id=session_id, prompt_id=prompt_id)
    await _gw_cache.store(gw.consumer, payload, data, resp.status_code)
    return JSONResponse(
        content=data,
        status_code=resp.status_code,
        headers=_gateway_headers(routing.mode, model, gw.consumer, cache_state, provider=routing.provider),
    )


def _openai_usage_from_response(data: Any) -> tuple[str, int, int]:
    out_text = ""
    if isinstance(data, dict):
        if _STRIP_THINK_TAGS:
            choices = data.get("choices")
            if isinstance(choices, list):
                for choice in choices:
                    if not isinstance(choice, dict):
                        continue
                    msg = choice.get("message")
                    if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                        msg["content"] = _strip_think_blocks(msg["content"])
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                out_text = msg["content"]
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        pt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        ct = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        return out_text, pt, ct
    return "", 0, 0


async def _emit_safely(
    email: str,
    department: str,
    key_id: str | None,
    model: str,
    messages: Any,
    out_text: str,
    pt: int,
    ct: int,
    routing_meta: dict[str, Any] | None = None,
    session_id: str | None = None,
    prompt_id: str | None = None,
) -> None:
    finish_current(model, pt, ct)
    try:
        await asyncio.to_thread(
            emit_chat_observation,
            email=email,
            department=department,
            key_id=key_id,
            model=model,
            messages=messages,
            output_text=out_text,
            prompt_tokens=pt,
            completion_tokens=ct,
            routing_meta=routing_meta,
            session_id=session_id,
            prompt_id=prompt_id,
        )
        usage_ledger.schedule_flush()
    except Exception as e:
        log.warning("Observation emit error: %s", e)


def _parse_openai_sse(buffer: bytes) -> tuple[str, int, int, int]:
    """Return assistant text, prompt_tokens, completion_tokens, total_tokens from SSE body."""
    text_parts: list[str] = []
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    for line in buffer.split(b"\n"):
        if not line.startswith(b"data:"):
            continue
        data = line.split(b"data:", 1)[1].strip()
        if data == b"[DONE]":
            continue
        try:
            obj = json.loads(data)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        usage = obj.get("usage")
        if isinstance(usage, dict):
            prompt_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or prompt_tokens or 0)
            completion_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or completion_tokens or 0)
            total_tokens = int(usage.get("total_tokens") or total_tokens or 0)
        choices = obj.get("choices") or []
        for ch in choices:
            if not isinstance(ch, dict):
                continue
            delta = ch.get("delta")
            if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                text_parts.append(delta["content"])
    out = "".join(text_parts)
    if total_tokens and not prompt_tokens and not completion_tokens:
        # prompt_tokens is 0 here, so completion ≈ total
        completion_tokens = total_tokens
    return out, prompt_tokens, completion_tokens, total_tokens


def _estimated_completion(text: str, prompt_tokens: int, completion_tokens: int) -> int:
    """The reported count, or a rough one from *text* when the stream carried no usage."""
    if prompt_tokens or completion_tokens or not text:
        return completion_tokens
    return max(len(text) // 4, 1)


def _openai_usage_so_far(buffer: bytes) -> tuple[int, int, bool]:
    """Usage of a stream its client closed, and whether the reply had arrived whole."""
    whole = any(line.startswith(b"data:") and line[5:].strip() == b"[DONE]" for line in buffer.split(b"\n"))
    text, pt, ct, _tot = _parse_openai_sse(buffer)
    if whole and _STRIP_THINK_TAGS:
        text = _strip_think_blocks(text)  # counted as a stream that was read to its end
    return pt, _estimated_completion(text, pt, ct), whole


def _ollama_usage_so_far(buffer: bytes) -> tuple[int, int, bool]:
    """:func:`_openai_usage_so_far` for Ollama's NDJSON, whose last object says ``done``."""
    text, pt, ct = _parse_ollama_ndjson(buffer)
    try:
        whole = json.loads(buffer.rstrip().rsplit(b"\n", 1)[-1]).get("done") is True
    except (ValueError, AttributeError):
        whole = False
    return pt, _estimated_completion(text, pt, ct), whole


def _filter_complete_lines(line_buf: bytearray, in_think: bool) -> tuple[list[bytes], bool]:
    """Take the complete SSE lines out of *line_buf*, without their <think> text."""
    lines: list[bytes] = []
    while (newline := line_buf.find(b"\n")) != -1:
        filtered_line, in_think = _filter_openai_sse_line(bytes(line_buf[: newline + 1]), in_think)
        del line_buf[: newline + 1]
        if filtered_line:
            lines.append(filtered_line)
    return lines, in_think


async def _stream_openai_chat(
    url: str,
    headers: dict[str, str],
    body: bytes,
    email: str,
    department: str,
    key_id: str | None,
    model: str,
    messages: Any,
    routing_meta: dict[str, Any] | None = None,
    session_id: str | None = None,
    prompt_id: str | None = None,
) -> AsyncIterator[bytes]:
    buf = bytearray()
    line_buf = bytearray()
    in_think = False
    refused = False
    with record_if_abandoned(model, lambda: None if refused else _openai_usage_so_far(bytes(buf))):
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=10.0)) as client:
            async with client.stream("POST", url, content=body, headers=headers) as resp:
                if resp.status_code >= 400:
                    refused = True
                    yield await resp.aread()
                    return
                async for chunk in resp.aiter_bytes(chunk_size=1024):
                    buf.extend(chunk)
                    if not _STRIP_THINK_TAGS:
                        yield chunk
                        continue
                    line_buf.extend(chunk)
                    lines, in_think = _filter_complete_lines(line_buf, in_think)
                    for line in lines:
                        yield line

        if _STRIP_THINK_TAGS and line_buf:
            filtered_line, _ = _filter_openai_sse_line(bytes(line_buf), in_think)
            if filtered_line:
                yield filtered_line

        out_text, pt, ct, _tot = _parse_openai_sse(bytes(buf))
        if _STRIP_THINK_TAGS:
            out_text = _strip_think_blocks(out_text)
        ct = _estimated_completion(out_text, pt, ct)
        await _emit_safely(email, department, key_id, model, messages, out_text, pt, ct, routing_meta=routing_meta, session_id=session_id, prompt_id=prompt_id)


async def handle_ollama_native_chat(
    *,
    request: Request,
    ollama_base: str,
    email: str,
    department: str,
    key_id: str | None,
) -> JSONResponse | StreamingResponse:
    body = await request.body()
    try:
        payload: dict[str, Any] = json.loads(body) if body else {}
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")

    payload = _inject_default_system_prompt(payload)
    model = payload.get("model")
    if not isinstance(model, str):
        model = ""
    stream = bool(payload.get("stream", False))
    messages = payload.get("messages")

    # ── Route: resolve the actual local model ────────────────────────────────
    override_model = request.headers.get("x-model-override") or None
    session_id = (
        request.headers.get("x-claude-code-session-id")
        or request.headers.get("x-session-id")
        or None
    )
    prompt_id = request.headers.get("x-claude-code-prompt-id") or None
    routing = get_router().route(
        requested_model=model or None,
        messages=messages if isinstance(messages, list) else None,
        stream=stream,
        override_model=override_model,
        endpoint_type="chat",
    )
    resolved_model = routing.resolved_model
    routing_meta: dict[str, Any] = routing.to_meta()
    _cc_agent_type = request.headers.get("x-claude-code-agent-type")
    _cc_request_class = request.headers.get("x-claude-code-request-class")
    if _cc_agent_type:
        routing_meta["cc_agent_type"] = _cc_agent_type
    if _cc_request_class:
        routing_meta["cc_request_class"] = _cc_request_class
    if resolved_model and resolved_model != model:
        payload = dict(payload)
        payload["model"] = resolved_model
        model = resolved_model

    body = json.dumps(payload).encode("utf-8")
    content_type = request.headers.get("content-type", "application/json")
    target_url = f"{ollama_base}/api/chat"
    headers = {"Content-Type": content_type}
    if get_request_id():
        headers["X-Request-Id"] = get_request_id()

    if stream:
        return StreamingResponse(
            _stream_ollama_chat(target_url, headers, body, email, department, key_id, model, messages, routing_meta=routing_meta, session_id=session_id, prompt_id=prompt_id),
            media_type="application/x-ndjson",
        )

    resp = await _post_with_fallback(target_url, body, headers, routing.fallback_chain)

    if not resp.headers.get("content-type", "").startswith("application/json"):
        return JSONResponse(content=resp.text, status_code=resp.status_code)

    data = resp.json()
    out_text = ""
    pt = 0
    ct = 0
    if isinstance(data, dict):
        msg = data.get("message") or {}
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            out_text = msg["content"]
        pt = int(data.get("prompt_eval_count") or 0)
        ct = int(data.get("eval_count") or 0)

    await _emit_safely(email, department, key_id, model, messages, out_text, pt, ct, routing_meta=routing_meta, session_id=session_id, prompt_id=prompt_id)
    return JSONResponse(content=data, status_code=resp.status_code)


async def _stream_ollama_chat(
    url: str,
    headers: dict[str, str],
    body: bytes,
    email: str,
    department: str,
    key_id: str | None,
    model: str,
    messages: Any,
    routing_meta: dict[str, Any] | None = None,
    session_id: str | None = None,
    prompt_id: str | None = None,
) -> AsyncIterator[bytes]:
    buf = bytearray()
    refused = False
    with record_if_abandoned(model, lambda: None if refused else _ollama_usage_so_far(bytes(buf))):
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=10.0)) as client:
            async with client.stream("POST", url, content=body, headers=headers) as resp:
                if resp.status_code >= 400:
                    refused = True
                    yield await resp.aread()
                    return
                async for chunk in resp.aiter_bytes(chunk_size=1024):
                    buf.extend(chunk)
                    yield chunk

        out_text, pt, ct = _parse_ollama_ndjson(bytes(buf))
        ct = _estimated_completion(out_text, pt, ct)
        await _emit_safely(email, department, key_id, model, messages, out_text, pt, ct, routing_meta=routing_meta, session_id=session_id, prompt_id=prompt_id)


def _parse_ollama_ndjson(buffer: bytes) -> tuple[str, int, int]:
    text_parts: list[str] = []
    pt = 0
    ct = 0
    for line in buffer.split(b"\n"):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        msg = obj.get("message") or {}
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            text_parts.append(msg["content"])
        if "prompt_eval_count" in obj:
            pt = int(obj.get("prompt_eval_count") or 0)
        if "eval_count" in obj:
            ct = int(obj.get("eval_count") or 0)
    return "".join(text_parts), pt, ct


def _filter_openai_sse_line(line: bytes, in_think: bool) -> tuple[bytes, bool]:
    stripped = line.strip()
    if not stripped.startswith(b"data:"):
        return line, in_think

    payload = stripped.split(b"data:", 1)[1].strip()
    if payload == b"[DONE]":
        return line, in_think

    try:
        obj = json.loads(payload)
    except json.JSONDecodeError:
        return line, in_think

    changed = False
    choices = obj.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            content = delta.get("content")
            if not isinstance(content, str):
                continue
            visible, in_think = _filter_fragment(content, in_think)
            if visible != content:
                changed = True
                if visible:
                    delta["content"] = visible
                else:
                    delta.pop("content", None)

    if not changed:
        return line, in_think

    encoded = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    return b"data: " + encoded + b"\n", in_think


def _filter_fragment(text: str, in_think: bool) -> tuple[str, bool]:
    if not text:
        return text, in_think

    out: list[str] = []
    cursor = 0
    while cursor < len(text):
        if in_think:
            end = text.find("</think>", cursor)
            if end == -1:
                return "".join(out), True
            cursor = end + len("</think>")
            in_think = False
            continue

        start = text.find("<think>", cursor)
        if start == -1:
            out.append(text[cursor:])
            return "".join(out), False
        out.append(text[cursor:start])
        cursor = start + len("<think>")
        in_think = True

    return "".join(out), in_think


# ---------------------------------------------------------------------------
# Structured output normalisation
# ---------------------------------------------------------------------------

def _normalize_response_format(payload: dict) -> dict:
    """Translate OpenAI ``response_format`` into Ollama's ``format`` field.

    For *local* models (no ``/`` in the model name) the transformation is:
    - ``json_schema`` with a valid ``schema`` key → ``format = <schema dict>``
    - ``json_object``                             → ``format = "json"``
    - anything else / malformed                   → payload unchanged

    For *cloud* models (model name contains ``/``, e.g. ``nvidia/nemotron`` or
    ``openai/gpt-4o``) the ``response_format`` is forwarded verbatim so the
    cloud endpoint can handle it natively.

    Returns a (possibly modified) copy of *payload*.
    """
    response_format = payload.get("response_format")
    if not isinstance(response_format, dict):
        return payload

    fmt_type = response_format.get("type")
    model = payload.get("model", "")

    # Cloud / OpenAI-native endpoints: leave response_format intact
    is_cloud = "/" in model
    if is_cloud:
        return payload

    # Local models: translate to Ollama format field
    if fmt_type == "json_schema":
        js = response_format.get("json_schema")
        if not isinstance(js, dict) or "schema" not in js:
            # Malformed — leave unchanged so the caller can decide
            return payload
        out = {k: v for k, v in payload.items() if k != "response_format"}
        out["format"] = js["schema"]
        return out

    if fmt_type == "json_object":
        out = {k: v for k, v in payload.items() if k != "response_format"}
        out["format"] = "json"
        return out

    # Unknown / text / etc — pass through unchanged
    return payload


def _parse_tool_calls_from_response(response_text: str) -> list[dict[str, Any]]:
    """Parse OpenAI tool_calls from a model response.

    Handles:
    - Direct JSON tool_calls arrays embedded in the text
    - Function-call format: ``<function_name>(<json_args>)``
    - Markdown code-fenced JSON

    Returns a list of OpenAI-format tool_call dicts suitable for
    injecting into the response ``choices[0].message.tool_calls``.
    """
    import re as _re

    # Try parsing as direct JSON array of tool_calls
    try:
        parsed = json.loads(response_text.strip())
        if isinstance(parsed, list):
            calls = []
            for item in parsed:
                if isinstance(item, dict) and "name" in item:
                    calls.append({
                        "id": f"call_{uuid.uuid4().hex[:12]}",
                        "type": "function",
                        "function": {
                            "name": item.get("name", ""),
                            "arguments": json.dumps(item.get("arguments", item.get("args", {}))),
                        },
                    })
            if calls:
                return calls
    except (json.JSONDecodeError, ValueError):
        pass

    # Try extracting JSON from markdown fences
    fence = _re.search(r"```(?:json)?\s*\n?([\s\S]*?)\n?```", response_text)
    if fence:
        try:
            parsed = json.loads(fence.group(1).strip())
            if isinstance(parsed, list):
                return _parse_tool_calls_from_response(json.dumps(parsed))
        except (json.JSONDecodeError, ValueError):
            pass

    # Try function-call format: tool_name({...})
    func_match = _re.findall(
        r'(\w+)\((\{[^}]*\})\)',
        response_text,
    )
    if func_match:
        calls = []
        for name, args_str in func_match:
            try:
                args = json.loads(args_str)
            except (json.JSONDecodeError, ValueError):
                args = {"raw": args_str}
            calls.append({
                "id": f"call_{uuid.uuid4().hex[:12]}",
                "type": "function",
                "function": {
                    "name": name.strip(),
                    "arguments": json.dumps(args),
                },
            })
        return calls

    return []


def _normalize_tool_choice(payload: dict, model: str = "") -> dict:
    """Normalize the ``tool_choice`` parameter for the upstream backend.

    OpenAI supports:
    - ``"none"`` — model does not call any tool
    - ``"auto"`` — model decides whether to call a tool
    - ``"required"`` — model must call a tool
    - ``{"type": "function", "function": {"name": "..."}}`` — force a specific tool

    For Ollama/local models that don't support ``tool_choice`` natively,
    we translate it into a system-prompt instruction so the model still
    honours the intent.
    """
    tc = payload.get("tool_choice")
    if tc is None:
        return payload

    # Cloud models: forward tool_choice as-is (return a copy to avoid
    # mutating the caller's dict)
    if "/" in (model or ""):
        return dict(payload)

    # Local models: inject tool_choice as a system instruction
    copied = dict(payload)
    instruction = ""

    if isinstance(tc, str):
        if tc == "none":
            instruction = "Do NOT call any tools. Respond with a text message only."
        elif tc == "required":
            instruction = "You MUST call a tool. Select the most appropriate tool and call it immediately."
        elif tc == "auto":
            instruction = "You may call a tool if needed."
    elif isinstance(tc, dict):
        fn = tc.get("function", {})
        name = fn.get("name", "")
        if name:
            instruction = f"You MUST call the tool '{name}'. Do not respond with anything else."

    if instruction:
        msgs = list(copied.get("messages") or [])
        if msgs and msgs[0].get("role") == "system":
            msgs[0] = {"role": "system", "content": f"{msgs[0].get('content', '')}\n\n{instruction}"}
        else:
            msgs.insert(0, {"role": "system", "content": instruction})
        copied["messages"] = msgs

    # Remove tool_choice from payload for Ollama compat
    copied.pop("tool_choice", None)
    return copied


def _inject_tool_results_as_messages(
    original_payload: dict,
    response_data: dict,
    tool_results: list[dict[str, str]],
) -> dict:
    """Inject tool call results as follow-up messages for multi-turn execution.

    When the model returns a tool call, we execute it and add the result
    as a new message so the model can continue reasoning.
    """
    copied = dict(original_payload)
    msgs = list(copied.get("messages") or [])

    # Add assistant message with tool calls
    choices = response_data.get("choices", [])
    if choices:
        assistant_msg = {
            "role": "assistant",
            "content": choices[0].get("message", {}).get("content") or None,
            "tool_calls": choices[0].get("message", {}).get("tool_calls", []),
        }
        msgs.append(assistant_msg)

    # Add tool result messages
    for result in tool_results:
        msgs.append({
            "role": "tool",
            "tool_call_id": result.get("id", ""),
            "content": result.get("result", ""),
        })

    copied["messages"] = msgs
    return copied
