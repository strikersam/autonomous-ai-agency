"""packages/ai/llm_tracing.py — GenAI semantic-convention attributes for routed LLM calls.

``traced_chat_completion`` wraps one routed call in an ``llm.chat`` span
(``services.otel_tracing``; a no-op span when tracing is off) and, once a
provider has answered, sets ``gen_ai.operation.name``, ``gen_ai.response.model``,
``gen_ai.system`` and the ``gen_ai.usage.*`` token counts. A call that raises
gets status ERROR and ``error.type`` (the exception class name, never its
message). Prompt and response text are never recorded. Tracing never fails or
alters a call.
"""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

log = logging.getLogger("qwen-proxy")

TRACER_NAME = "llm"


def usage_attributes(body: Any) -> dict[str, int]:
    """Token counts from an OpenAI-shaped response body; keys left out when absent."""
    usage = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(usage, dict):
        return {}
    out: dict[str, int] = {}
    for src, dst in (
        ("prompt_tokens", "gen_ai.usage.input_tokens"),
        ("completion_tokens", "gen_ai.usage.output_tokens"),
    ):
        value = usage.get(src)
        if isinstance(value, int) and not isinstance(value, bool):
            out[dst] = value
    return out


def result_attributes(result: Any) -> dict[str, Any]:
    """Attributes describing the provider answer in *result* (a ``ProviderResult``)."""
    attrs: dict[str, Any] = {
        "gen_ai.operation.name": "chat",
        "gen_ai.response.model": str(result.model),
        "gen_ai.system": str(result.provider.provider_id),
        "llm.cache_hit": bool(result.cache_hit),
        "llm.attempts": len(result.attempts),
    }
    try:
        attrs.update(usage_attributes(result.response.json()))
    except Exception:  # streaming or non-JSON body: no token counts
        log.debug("llm tracing: no usage in the response body")
    return attrs


async def traced_chat_completion(call: Callable[[], Awaitable[Any]]) -> Any:
    """Run *call* inside an ``llm.chat`` span and tag the span from its result."""
    try:
        from services.otel_tracing import get_tracer

        span = get_tracer(TRACER_NAME).start_span("llm.chat")
    except Exception:
        log.debug("llm tracing: could not open the span", exc_info=True)
        return await call()
    try:
        result = await call()
    except BaseException as exc:
        _mark_error(span, exc)
        _end(span)
        raise
    try:
        for key, value in result_attributes(result).items():
            span.set_attribute(key, value)
    except Exception:
        log.debug("llm tracing: could not tag the span", exc_info=True)
    _end(span)
    return result


def _mark_error(span: Any, exc: BaseException) -> None:
    """Tag *span* as failed with the exception class only; the message may hold secrets."""
    error_type = type(exc).__name__
    try:
        span.set_attribute("error.type", error_type)
    except Exception:
        log.debug("llm tracing: could not set error.type", exc_info=True)
    set_status = getattr(span, "set_status", None)
    if set_status is None:
        return
    try:
        from services.otel_tracing import otel_status_error

        status = otel_status_error(error_type)
        if status is not None:
            set_status(status)
    except Exception:
        log.debug("llm tracing: could not set the error status", exc_info=True)


def _end(span: Any) -> None:
    try:
        span.end()
    except Exception:
        log.debug("llm tracing: could not end the span", exc_info=True)
