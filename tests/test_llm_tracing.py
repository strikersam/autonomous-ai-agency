"""GenAI semantic-convention attributes on routed LLM spans (backlog #2018 item 1)."""
from __future__ import annotations

import httpx
import pytest

from packages.ai import llm_tracing
from packages.ai.router import ProviderAttempt, ProviderConfig, ProviderResult


class _Span:
    def __init__(self) -> None:
        self.attrs: dict = {}
        self.ended = 0
        self.status = None

    def set_status(self, status) -> None:
        self.status = status

    def set_attribute(self, k, v) -> None:
        self.attrs[k] = v

    def end(self) -> None:
        self.ended += 1


class _Tracer:
    def __init__(self) -> None:
        self.span = _Span()

    def start_span(self, name, **kw):
        return self.span


def _result(body: dict, model: str = "m-answered") -> ProviderResult:
    return ProviderResult(
        response=httpx.Response(200, json=body),
        provider=ProviderConfig(provider_id="nvidia", type="openai", base_url="http://x"),
        model=model,
        attempts=[ProviderAttempt("groq", "m-first", 429), ProviderAttempt("nvidia", model, 200)],
    )


@pytest.fixture
def tracer(monkeypatch):
    t = _Tracer()
    monkeypatch.setattr("services.otel_tracing.get_tracer", lambda name=None: t)
    return t


@pytest.mark.asyncio
async def test_span_carries_model_operation_and_token_counts(tracer):
    body = {"choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 7}}

    async def call():
        return _result(body)

    await llm_tracing.traced_chat_completion(call)
    a = tracer.span.attrs
    assert a["gen_ai.operation.name"] == "chat"
    assert a["gen_ai.response.model"] == "m-answered"  # the model that answered after failover
    assert a["gen_ai.usage.input_tokens"] == 11
    assert a["gen_ai.usage.output_tokens"] == 7
    assert tracer.span.ended == 1


@pytest.mark.asyncio
async def test_no_prompt_or_response_text_is_recorded(tracer):
    body = {"choices": [{"message": {"content": "SECRET-ANSWER"}}], "usage": {}}

    async def call():
        return _result(body)

    await llm_tracing.traced_chat_completion(call)
    assert "SECRET-ANSWER" not in repr(tracer.span.attrs)


@pytest.mark.asyncio
async def test_missing_usage_leaves_token_keys_out(tracer):
    async def call():
        return _result({"choices": []})

    await llm_tracing.traced_chat_completion(call)
    assert "gen_ai.usage.input_tokens" not in tracer.span.attrs


@pytest.mark.asyncio
async def test_failure_propagates_and_ends_span(tracer):
    async def call():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await llm_tracing.traced_chat_completion(call)
    assert tracer.span.ended == 1


@pytest.mark.asyncio
async def test_tracing_off_returns_result_unchanged():
    # default env: OTEL_ENABLED unset -> no-op tracer
    res = _result({"usage": {"prompt_tokens": 1}})

    async def call():
        return res

    assert await llm_tracing.traced_chat_completion(call) is res


@pytest.mark.asyncio
async def test_tracer_failure_never_fails_the_call(monkeypatch):
    def boom(name=None):
        raise RuntimeError("no tracer")

    monkeypatch.setattr("services.otel_tracing.get_tracer", boom)
    res = _result({})

    async def call():
        return res

    assert await llm_tracing.traced_chat_completion(call) is res


@pytest.mark.asyncio
async def test_router_chat_completion_goes_through_the_span(tracer, monkeypatch):
    from packages.ai.router import ProviderRouter

    res = _result({"usage": {"prompt_tokens": 2, "completion_tokens": 3}})

    async def fake(self, payload, **kw):
        return res

    monkeypatch.setattr(ProviderRouter, "_chat_completion", fake)
    router = ProviderRouter.__new__(ProviderRouter)
    assert await router.chat_completion({"model": "x"}) is res
    assert tracer.span.attrs["gen_ai.usage.output_tokens"] == 3


@pytest.mark.asyncio
async def test_failed_call_marks_span_error_without_message(tracer, monkeypatch):
    # opentelemetry is optional (not in requirements.txt): stub the status factory.
    monkeypatch.setattr(
        "services.otel_tracing.otel_status_error", lambda desc: ("ERROR", desc)
    )

    async def call():
        raise RuntimeError("secret detail")

    with pytest.raises(RuntimeError, match="secret detail"):
        await llm_tracing.traced_chat_completion(call)
    span = tracer.span
    assert span.attrs["error.type"] == "RuntimeError"
    assert span.status == ("ERROR", "RuntimeError")
    assert "secret detail" not in repr(span.attrs)
    assert span.ended == 1


@pytest.mark.asyncio
async def test_failed_call_uses_real_otel_error_status(tracer):
    trace = pytest.importorskip("opentelemetry.trace")

    async def call():
        raise RuntimeError("secret detail")

    with pytest.raises(RuntimeError):
        await llm_tracing.traced_chat_completion(call)
    assert tracer.span.status.status_code == trace.StatusCode.ERROR
    assert tracer.span.status.description == "RuntimeError"


@pytest.mark.asyncio
async def test_successful_call_does_not_set_error(tracer):
    async def call():
        return _result({"usage": {"prompt_tokens": 1}})

    await llm_tracing.traced_chat_completion(call)
    assert "error.type" not in tracer.span.attrs
    assert tracer.span.status is None


@pytest.mark.asyncio
async def test_span_without_set_status_still_reraises(monkeypatch):
    class _Bare:
        def __init__(self) -> None:
            self.attrs: dict = {}
            self.ended = 0

        def set_attribute(self, k, v) -> None:
            self.attrs[k] = v

        def end(self) -> None:
            self.ended += 1

    bare = _Bare()

    class _T:
        def start_span(self, name, **kw):
            return bare

    monkeypatch.setattr("services.otel_tracing.get_tracer", lambda name=None: _T())

    async def call():
        raise ValueError("x")

    with pytest.raises(ValueError):
        await llm_tracing.traced_chat_completion(call)
    assert bare.attrs["error.type"] == "ValueError"
    assert bare.ended == 1
