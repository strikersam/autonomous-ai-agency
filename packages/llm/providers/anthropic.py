"""packages/llm/providers/anthropic.py — Anthropic Messages API adapter.

Anthropic differs from the OpenAI shape in four ways that matter here: the
system prompt is a top-level field rather than a message, tools use
``input_schema`` instead of a nested ``function`` object, tool results come
back as content blocks, and streaming is a typed SSE event sequence rather
than uniform deltas. Everything else is shared with the base adapter.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from packages.llm.providers.base import (
    LLMProvider,
    classify_error,
    retry_after_seconds,
)
from packages.llm.types import (
    LLMRequest,
    LLMResponse,
    PermanentError,
    StreamChunk,
    ToolCall,
    TransientError,
    Usage,
)

log = logging.getLogger("llm.providers.anthropic")

DEFAULT_API_VERSION = "2023-06-01"

# Beta header required to use the extended 1-hour prompt cache TTL.
_EXTENDED_CACHE_TTL_BETA = "extended-cache-ttl-2025-04-11"

# Anthropic's extended-thinking floor: a request with a budget below this is
# rejected outright, so an invalid one must never be sent.
_MIN_THINKING_BUDGET_TOKENS = 1024

# Models with an adaptive-thinking layer (the Claude 4.7+ / 5 family). They
# reject BOTH legacy sampling params (temperature / top_p / top_k) AND the legacy
# thinking.type="enabled" budget with HTTP 400 — sampling and thinking depth are
# controlled by output_config.effort instead. Opus 4.6 / Sonnet 4.6 and older
# still accept both, so they are deliberately absent.
#
# One canonical set, exposed under two names for the two distinct constraints it
# currently governs, because no shipping model splits them (a model either has
# adaptive thinking and rejects both, or is legacy and accepts both). Public
# because the legacy brain (packages/ai/router.py::_anthropic_payload) builds its
# own Anthropic payload and must apply the same guards — one source of truth so a
# new Claude model can never be guarded in one path and forgotten in the other.
ADAPTIVE_THINKING_MODELS: frozenset[str] = frozenset({
    "claude-opus-5",
    "claude-opus-5-5",
    "claude-opus-5-5-20260922",
    "claude-opus-4-8",
    "claude-opus-4-7",
    "claude-sonnet-5",
    "claude-sonnet-5-5",
    "claude-sonnet-5-5-20260929",
    "claude-fable-5",
    "claude-fable-5-1",
    "claude-fable-5-2",
    "claude-mythos-5",
    "claude-mythos-5-1",
    "claude-mythos-5-2",
    "claude-mythos-preview",
    # Added 2026-12-12: Haiku 5.5 is the first Haiku in the adaptive-thinking
    # family. Like Opus/Sonnet 5.5, it rejects temperature/top_p/top_k.
    "claude-haiku-5-5",
    "claude-haiku-5-5-20261007",
})

# Sending temperature / top_p / top_k to these returns HTTP 400.
NO_TEMPERATURE_MODELS: frozenset[str] = ADAPTIVE_THINKING_MODELS

# Sending the legacy thinking.type="enabled" budget to these returns HTTP 400.
NO_EXTENDED_THINKING_MODELS: frozenset[str] = ADAPTIVE_THINKING_MODELS

# Valid effort levels accepted by output_config.effort.
_VALID_EFFORT_LEVELS: frozenset[str] = frozenset({
    "low", "medium", "high", "xhigh", "max",
})


class AnthropicProvider(LLMProvider):
    """Adapter for ``POST /v1/messages``."""

    kind = "anthropic"

    def auth_headers(self, api_key: str) -> dict[str, str]:
        headers = dict(self.config.extra_headers)
        headers["anthropic-version"] = self.config.api_version or DEFAULT_API_VERSION
        if api_key:
            headers["x-api-key"] = api_key
        # Merge with whatever anthropic-beta value extra_headers already
        # configured rather than overwriting it — an operator-configured beta
        # (e.g. a different experimental capability) must survive alongside
        # the ones this adapter turns on for prompt_caching/thinking_budget.
        betas: list[str] = []
        for value in (headers.get("anthropic-beta") or "").split(","):
            value = value.strip()
            if value and value not in betas:
                betas.append(value)
        if self.config.prompt_caching and "prompt-caching-2024-07-31" not in betas:
            betas.append("prompt-caching-2024-07-31")
        if (
            self.config.prompt_caching
            and getattr(self.config, "cache_ttl", "5m") == "1h"
            and _EXTENDED_CACHE_TTL_BETA not in betas
        ):
            betas.append(_EXTENDED_CACHE_TTL_BETA)
        if self.config.thinking_budget > 0 and "interleaved-thinking-2025-05-14" not in betas:
            betas.append("interleaved-thinking-2025-05-14")
        if betas:
            headers["anthropic-beta"] = ",".join(betas)
        return headers

    def build_payload(self, request: LLMRequest, model: str) -> dict[str, Any]:
        system_parts, messages = self._convert_messages(request.messages)
        no_temperature = model in NO_TEMPERATURE_MODELS

        # Anthropic's API doesn't accept response_format.  When JSON mode is
        # requested, inject the constraint as a system-prompt instruction so the
        # model still honours it.  This mirrors what the legacy router does via
        # packages/ai/structured_output.py — kept inline here to avoid coupling
        # packages/llm to packages/ai.
        if request.response_format:
            instr = self._json_instruction(request.response_format)
            if instr:
                system_parts.append(instr)

        # Rolling conversation cache breakpoints: mark the most-recent stable
        # message so Anthropic caches the history prefix on multi-turn calls.
        # Separate from system-prompt caching (_build_system) and tool-list
        # caching (payload["tools"] block below) — each uses one of the four
        # cache_control slots Anthropic allows per request.
        if self.config.prompt_caching:
            messages = self._add_conversation_cache_breakpoints(
                messages, cache_control=self._cache_control()
            )

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages or [{"role": "user", "content": ""}],
            "max_tokens": request.max_tokens,
        }
        # Claude Sonnet 5, Fable 5, and Mythos 5 reject non-default temperature/
        # top_p/top_k with HTTP 400 — their adaptive thinking layer handles
        # sampling internally.  Skip the field for those models entirely.
        if not no_temperature:
            payload["temperature"] = request.temperature

        if system_parts:
            payload["system"] = self._build_system(system_parts)
        if request.tools:
            converted_tools = [self._convert_tool(t) for t in request.tools]
            # Prompt-cache the tool list (C6): mark the last tool with
            # cache_control so Anthropic caches everything up to and including
            # the tool definitions.  This saves ~50–80% of tool-list tokens on
            # every subsequent call in the same session, at negligible overhead.
            # Guarded by the same prompt_caching flag that controls system
            # caching, so operators can disable it via ANTHROPIC_PROMPT_CACHING=off.
            if self.config.prompt_caching and converted_tools:
                last = dict(converted_tools[-1])
                last["cache_control"] = self._cache_control()
                converted_tools = converted_tools[:-1] + [last]
            payload["tools"] = converted_tools
            if request.tool_choice is not None:
                payload["tool_choice"] = self._convert_tool_choice(request.tool_choice)

        # request.extra is merged before the provider-enforced fields below,
        # not after: extended thinking requires temperature=1, and applying
        # extra afterwards let a caller-supplied temperature (or a stray
        # "thinking" key) silently defeat that requirement.
        # Also strip temperature/top_p/top_k from extra for no-temperature models.
        extra = dict(request.extra)
        if no_temperature:
            extra.pop("temperature", None)
            extra.pop("top_p", None)
            extra.pop("top_k", None)
        payload.update(extra)

        # Legacy extended thinking: only for models that still support it.
        # Newer adaptive-thinking models (Opus 5, Sonnet 5, Fable 5, Opus 4.7/4.8)
        # return HTTP 400 when thinking.type="enabled" is sent.
        if model not in NO_EXTENDED_THINKING_MODELS:
            thinking = self._thinking_config(request)
            if thinking is not None:
                payload["thinking"] = thinking
                payload["temperature"] = 1  # required for extended thinking

        # output_config.effort: the new per-request thinking-depth control for
        # adaptive-thinking models (Fable 5, Opus 5, Sonnet 5, Opus 4.7/4.8…).
        # Request-level effort takes priority over the provider default.
        effort = request.effort or self.config.default_effort
        if effort and effort in _VALID_EFFORT_LEVELS:
            payload["output_config"] = {"effort": effort}

        # Server-side fallbacks (2026-07-01): when enabled, Anthropic re-runs refused
        # requests on a recommended alternative model for that refusal category.
        # Paired with the server-side-fallback-2026-07-01 beta header in auth_headers.
        if getattr(self.config, "server_fallback", False):
            payload["fallbacks"] = {"mode": "default"}

        return payload

    @classmethod
    def _convert_messages(
        cls, messages: list[dict[str, Any]],
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """Translate OpenAI-shaped messages into Anthropic's system/turn split."""
        system_parts: list[str] = []
        converted: list[dict[str, Any]] = []
        for message in messages:
            role = message.get("role")
            content = message.get("content")

            if role == "system":
                system_parts.append(
                    content if isinstance(content, str) else json.dumps(content)
                )
                continue

            if role == "tool":
                converted.append(cls._convert_tool_result(message))
                continue

            tool_calls = message.get("tool_calls") or []
            if role == "assistant" and tool_calls:
                converted.append(cls._convert_assistant_tool_calls(content, tool_calls))
                continue

            converted.append({
                "role": "assistant" if role == "assistant" else "user",
                "content": content,
            })
        return system_parts, converted

    @staticmethod
    def _convert_tool_result(message: dict[str, Any]) -> dict[str, Any]:
        """OpenAI carries a tool result as role="tool" with a tool_call_id;
        Anthropic needs a tool_result block on a user turn. Without this the
        second turn of any tool conversation arrives missing the block
        Anthropic requires and the request fails.
        """
        content = message.get("content")
        return {
            "role": "user",
            "content": [{
                "type": "tool_result",
                "tool_use_id": str(message.get("tool_call_id") or ""),
                "content": content if isinstance(content, str) else json.dumps(content),
            }],
        }

    @staticmethod
    def _convert_assistant_tool_calls(
        content: Any, tool_calls: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """OpenAI puts a tool call alongside the assistant's text; Anthropic
        needs tool_use blocks in the content array instead.
        """
        blocks: list[dict[str, Any]] = []
        if isinstance(content, str) and content:
            blocks.append({"type": "text", "text": content})
        for call in tool_calls:
            function = call.get("function") or {}
            raw_args = function.get("arguments")
            try:
                arguments = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
            except json.JSONDecodeError:
                arguments = {}
            blocks.append({
                "type": "tool_use",
                "id": str(call.get("id") or ""),
                "name": str(function.get("name") or ""),
                "input": arguments,
            })
        return {"role": "assistant", "content": blocks}

    def _cache_control(self) -> dict[str, Any]:
        """Return the cache_control block appropriate for this provider's TTL setting.

        Standard (5-minute): ``{"type": "ephemeral"}``
        Extended (1-hour):   ``{"type": "ephemeral", "ttl": "1h"}``

        Requires ``extended-cache-ttl-2025-04-11`` in the beta header, which
        ``auth_headers`` adds automatically when ``config.cache_ttl == "1h"``.
        The 1-hour write costs ~60% more than the default, but subsequent reads
        within the hour are free, making it cost-effective for agent sessions
        longer than a few minutes.
        """
        if getattr(self.config, "cache_ttl", "5m") == "1h":
            return {"type": "ephemeral", "ttl": "1h"}
        return {"type": "ephemeral"}

    def _build_system(self, system_parts: list[str]) -> str | list[dict[str, Any]]:
        system_text = "\n\n".join(system_parts)
        if not self.config.prompt_caching:
            return system_text
        return [{"type": "text", "text": system_text, "cache_control": self._cache_control()}]

    @staticmethod
    def _add_conversation_cache_breakpoints(
        messages: list[dict[str, Any]],
        *,
        stable_back: int = 2,
        cache_control: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Add a rolling cache_control breakpoint to the most-recent stable message.

        In a multi-turn agent loop the message history grows by two entries per
        turn (one assistant turn + one user turn).  Marking messages[-stable_back]
        with cache_control tells Anthropic to cache the stable history prefix so
        subsequent requests pay only for the new tokens at the trailing edge.

        ``stable_back`` defaults to 2: messages[-1] is always the new user turn
        (changes every request), while messages[-2] is the last assistant turn —
        stable until the model replies again — and is the natural cache frontier.

        ``cache_control`` overrides the block applied; defaults to the standard
        5-minute ephemeral cache.  Pass ``{"type": "ephemeral", "ttl": "1h"}`` to
        use the extended 1-hour TTL (requires the matching beta header).

        Returns a new list; the caller's list and its message dicts are not mutated.
        Does nothing if there are fewer than stable_back + 1 messages (no stable
        prefix to cache), or if the target message has no cacheable content.
        """
        cc = cache_control if cache_control is not None else {"type": "ephemeral"}

        if len(messages) < stable_back + 1:
            return messages

        result = list(messages)
        target_idx = len(result) - stable_back
        msg = dict(result[target_idx])
        content = msg.get("content")

        if isinstance(content, str) and content:
            # Plain-string content must become a block array to carry cache_control.
            msg["content"] = [{"type": "text", "text": content, "cache_control": cc}]
        elif isinstance(content, list) and content:
            # Block-array content: annotate the last block (any type is valid).
            blocks = list(content)
            last_block = dict(blocks[-1])
            last_block["cache_control"] = cc
            blocks[-1] = last_block
            msg["content"] = blocks
        else:
            return messages  # Nothing to annotate; return original.

        result[target_idx] = msg
        return result

    def _thinking_config(self, request: LLMRequest) -> dict[str, Any] | None:
        """Anthropic's extended-thinking constraints on ``budget_tokens``:
        at least 1024, and less than ``max_tokens`` unless the request uses
        tools (interleaved thinking lets the budget span every thinking
        block in the turn, so it may exceed max_tokens there). A budget that
        violates either is dropped instead of sent, since sending it 400s
        every request rather than just the misconfigured ones.
        """
        budget = self.config.thinking_budget
        if budget <= 0:
            return None
        if budget < _MIN_THINKING_BUDGET_TOKENS:
            log.warning(
                "Anthropic thinking_budget=%d is below the %d-token minimum — "
                "disabling extended thinking for this request",
                budget, _MIN_THINKING_BUDGET_TOKENS,
            )
            return None
        if not request.tools and budget >= request.max_tokens:
            log.warning(
                "Anthropic thinking_budget=%d >= max_tokens=%d with no tools — "
                "disabling extended thinking for this request (would 400)",
                budget, request.max_tokens,
            )
            return None
        return {"type": "enabled", "budget_tokens": budget}

    @staticmethod
    def _json_instruction(response_format: dict[str, Any]) -> str | None:
        """Return a system-prompt instruction that enforces JSON output.

        Anthropic's Messages API does not support ``response_format`` in the
        request body; the constraint must travel as part of the system prompt.
        Returns ``None`` for unknown or non-JSON format types so callers can
        skip the append safely.
        """
        fmt_type = response_format.get("type", "")
        _base = (
            "You MUST respond with a single valid JSON object only. "
            "Do not include any text, explanation, or markdown outside the JSON."
        )
        if fmt_type == "json_object":
            return _base
        if fmt_type == "json_schema":
            schema_body = response_format.get("json_schema") or {}
            name = schema_body.get("name", "")
            schema = schema_body.get("schema")
            if schema:
                try:
                    schema_str = json.dumps(schema, indent=2)
                    label = f"'{name}' " if name else ""
                    return (
                        f"You MUST respond with a single valid JSON object matching "
                        f"the {label}schema:\n{schema_str}\n\n{_base}"
                    )
                except (TypeError, ValueError):
                    pass
            return _base
        return None

    @staticmethod
    def _convert_tool(tool: dict[str, Any]) -> dict[str, Any]:
        """Accept both OpenAI and native Anthropic tool declarations."""
        if "input_schema" in tool:
            return tool
        function = tool.get("function") or tool
        return {
            "name": function.get("name", ""),
            "description": function.get("description", ""),
            "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
        }

    @staticmethod
    def _convert_tool_choice(choice: Any) -> Any:
        if isinstance(choice, str):
            if choice == "required":
                return {"type": "any"}
            if choice == "none":
                # Anthropic supports {"type": "none"}. Mapping it to "auto"
                # let the model emit tool_use blocks the caller forbade.
                return {"type": "none"}
            return {"type": "auto"}
        if isinstance(choice, dict) and choice.get("type") == "function":
            name = (choice.get("function") or {}).get("name")
            if name:
                return {"type": "tool", "name": name}
        return choice

    async def chat(
        self, request: LLMRequest, *, model: str, api_key: str, client: httpx.AsyncClient
    ) -> LLMResponse:
        started = time.monotonic()
        response = await client.post(
            self._url("v1/messages"),
            json=self.build_payload(request, model),
            headers={"Content-Type": "application/json", **self.auth_headers(api_key)},
            timeout=min(request.timeout_sec, self.config.timeout_sec),
        )
        latency_ms = int((time.monotonic() - started) * 1000)
        if response.status_code >= 400:
            error = classify_error(response.status_code, response.text, provider_id=self.id)
            if isinstance(error, TransientError):
                error.retry_after = retry_after_seconds(response.headers)
            raise error
        workspace_id = response.headers.get("anthropic-workspace-id")
        if workspace_id:
            log.debug("anthropic workspace-id: %s", workspace_id)
        return self._parse(response.json(), model=model, latency_ms=latency_ms, workspace_id=workspace_id)

    def _parse(
        self,
        data: dict[str, Any],
        *,
        model: str,
        latency_ms: int,
        workspace_id: str | None = None,
    ) -> LLMResponse:
        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        for index, block in enumerate(data.get("content") or []):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text_parts.append(str(block.get("text") or ""))
            elif block.get("type") == "tool_use":
                tool_calls.append(ToolCall(
                    id=str(block.get("id") or f"call_{index}"),
                    name=str(block.get("name") or ""),
                    arguments=json.dumps(block.get("input") or {}),
                    index=index,
                ))

        stop_reason = data.get("stop_reason")
        if stop_reason == "refusal":
            stop_details = data.get("stop_details") or {}
            category = stop_details.get("category")
            explanation = stop_details.get("explanation", "")
            log.warning(
                "Anthropic content refusal on %s — category=%s explanation=%s",
                model,
                category or "unknown",
                explanation[:200] if explanation else "(none)",
            )

        raw_usage = data.get("usage") or {}
        output_details = raw_usage.get("output_tokens_details") or {}
        from packages.ai.cost_tracker import anthropic_prompt_tokens

        usage = Usage(
            prompt_tokens=anthropic_prompt_tokens(raw_usage),
            completion_tokens=int(raw_usage.get("output_tokens") or 0),
            cached_tokens=int(raw_usage.get("cache_read_input_tokens") or 0),
            reasoning_tokens=int(output_details.get("reasoning_tokens") or 0),
        )
        raw = {**data}
        if workspace_id:
            raw["_anthropic_workspace_id"] = workspace_id
        return LLMResponse(
            text="".join(text_parts),
            model=str(data.get("model") or model),
            provider=self.id,
            usage=usage,
            tool_calls=tool_calls,
            finish_reason=stop_reason,
            latency_ms=latency_ms,
            cost_usd=self.cost(model, usage),
            raw=raw,
        )

    async def stream(  # type: ignore[override]
        self, request: LLMRequest, *, model: str, api_key: str, client: httpx.AsyncClient
    ) -> AsyncIterator[StreamChunk]:
        payload = self.build_payload(request, model)
        payload["stream"] = True
        tool_names: dict[int, str] = {}
        tool_ids: dict[int, str] = {}
        async with client.stream(
            "POST",
            self._url("v1/messages"),
            json=payload,
            headers={"Content-Type": "application/json", **self.auth_headers(api_key)},
            timeout=min(request.timeout_sec, self.config.timeout_sec),
        ) as response:
            if response.status_code >= 400:
                body = (await response.aread()).decode("utf-8", "replace")
                error = classify_error(response.status_code, body, provider_id=self.id)
                if isinstance(error, TransientError):
                    error.retry_after = retry_after_seconds(response.headers)
                raise error
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if not raw:
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                chunk = self._parse_event(event, model=model, tool_names=tool_names,
                                          tool_ids=tool_ids)
                if chunk is not None:
                    yield chunk

    def _parse_event(
        self,
        event: dict[str, Any],
        *,
        model: str,
        tool_names: dict[int, str],
        tool_ids: dict[int, str],
    ) -> StreamChunk | None:
        kind = event.get("type")
        index = int(event.get("index") or 0)

        if kind == "content_block_start":
            block = event.get("content_block") or {}
            if block.get("type") == "tool_use":
                tool_names[index] = str(block.get("name") or "")
                tool_ids[index] = str(block.get("id") or "")
            return None

        if kind == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                return StreamChunk(text=str(delta.get("text") or ""),
                                   provider=self.id, model=model)
            if delta.get("type") == "input_json_delta":
                return StreamChunk(
                    tool_calls=[ToolCall(
                        id=tool_ids.get(index, ""),
                        name=tool_names.get(index, ""),
                        arguments=str(delta.get("partial_json") or ""),
                        index=index,
                    )],
                    provider=self.id,
                    model=model,
                )
            return None

        if kind == "message_delta":
            delta = event.get("delta") or {}
            raw_usage = event.get("usage") or {}
            return StreamChunk(
                finish_reason=delta.get("stop_reason") or "stop",
                usage=Usage(completion_tokens=int(raw_usage.get("output_tokens") or 0)),
                provider=self.id,
                model=model,
            )
        return None

    async def health(self, *, api_key: str, client: httpx.AsyncClient) -> dict[str, Any]:
        started = time.monotonic()
        try:
            response = await client.get(
                self._url("v1/models"), headers=self.auth_headers(api_key), timeout=10.0
            )
            return {
                "healthy": response.status_code < 400,
                "status": response.status_code,
                "latency_ms": int((time.monotonic() - started) * 1000),
            }
        except Exception as exc:
            return {"healthy": False, "error": str(exc)[:200],
                    "latency_ms": int((time.monotonic() - started) * 1000)}

    async def list_models(self, *, api_key: str, client: httpx.AsyncClient) -> list[str]:
        try:
            response = await client.get(
                self._url("v1/models"), headers=self.auth_headers(api_key), timeout=15.0
            )
            if response.status_code >= 400:
                return list(self.config.models)
            data = response.json().get("data") or []
        except Exception:
            return list(self.config.models)
        return [str(m["id"]) for m in data if isinstance(m, dict) and m.get("id")] or list(
            self.config.models
        )


__all__ = ["AnthropicProvider", "PermanentError"]
