"""A reply cut off at the provider's output limit must not pass as complete.

Before this, the router's Anthropic, Ollama-native and Bedrock translations
hardcoded ``finish_reason: "stop"``, the failover client dropped the reason, and
the agent loop parsed whatever text came back, so a plan truncated at
``max_tokens`` was treated as a whole (malformed) answer.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from agent.loop import AgentRunner
from agent.truncation_guard import FilteredResponseError, TruncatedResponseError
from packages.ai.failover_client import _finish_reason
from packages.ai.router import ProviderRouter, _openai_finish_reason


def _resp(body: dict) -> httpx.Response:
    return httpx.Response(200, content=json.dumps(body).encode(),
                          headers={"content-type": "application/json"})


@pytest.mark.parametrize("native, expected", [
    ("max_tokens", "length"), ("length", "length"), ("MAX_TOKENS", "length"),
    ("end_turn", "stop"), ("tool_use", "stop"), ("stop", "stop"), (None, "stop"),
    ("refusal", "content_filter"), ("SAFETY", "content_filter"), ("content_filter", "content_filter"),
    ("guardrail_intervened", "content_filter"), ("PROHIBITED_CONTENT", "content_filter"),
])
def test_finish_reason_mapping(native, expected) -> None:
    assert _openai_finish_reason(native) == expected


def test_anthropic_translation_reports_truncation() -> None:
    body = {"content": [{"type": "text", "text": "partial"}], "stop_reason": "max_tokens",
            "usage": {"input_tokens": 1, "output_tokens": 1}}
    out = ProviderRouter._anthropic_to_openai_response(_resp(body), "claude-opus-5-5").json()
    assert out["choices"][0]["finish_reason"] == "length"
    body["stop_reason"] = "end_turn"
    out = ProviderRouter._anthropic_to_openai_response(_resp(body), "claude-opus-5-5").json()
    assert out["choices"][0]["finish_reason"] == "stop"


def test_translations_report_a_refusal() -> None:
    body = {"content": [{"type": "text", "text": "partial"}], "stop_reason": "refusal", "usage": {}}
    out = ProviderRouter._anthropic_to_openai_response(_resp(body), "claude-opus-5-5").json()
    assert out["choices"][0]["finish_reason"] == "content_filter"
    data = {"output": {"message": {"content": [{"text": "partial"}]}}, "stopReason": "content_filtered", "usage": {}}
    out = ProviderRouter._bedrock_response_to_openai(data, "anthropic.claude").json()
    assert out["choices"][0]["finish_reason"] == "content_filter"


def test_messages_route_reports_a_filtered_reply_as_a_refusal() -> None:
    from handlers.anthropic_compat import _finish_reason_to_stop_reason

    assert _finish_reason_to_stop_reason("content_filter") == "refusal"
    assert _finish_reason_to_stop_reason("stop") == "end_turn"


def test_ollama_native_translation_reports_truncation() -> None:
    body = {"message": {"role": "assistant", "content": "partial"}, "done_reason": "length"}
    out = ProviderRouter._ollama_native_to_openai_response(_resp(body), "qwen").json()
    assert out["choices"][0]["finish_reason"] == "length"


def test_bedrock_translation_reports_truncation() -> None:
    data = {"output": {"message": {"content": [{"text": "partial"}]}}, "stopReason": "max_tokens",
            "usage": {"inputTokens": 1, "outputTokens": 1}}
    out = ProviderRouter._bedrock_response_to_openai(data, "anthropic.claude").json()
    assert out["choices"][0]["finish_reason"] == "length"


def test_failover_reads_finish_reason() -> None:
    assert _finish_reason(_resp({"choices": [{"finish_reason": "length"}]})) == "length"
    assert _finish_reason(_resp({"choices": []})) is None


def _runner_with_failover(tmp_path: Path, monkeypatch, finish_reason) -> AgentRunner:
    import packages.ai.failover_client as fc

    async def fake_failover(payload, *, timeout_sec, role=None):
        return SimpleNamespace(text='{"steps": [', model=payload["model"],
                               prompt_tokens=1, completion_tokens=1, latency_ms=5,
                               finish_reason=finish_reason)

    monkeypatch.setattr(fc, "failover_chat_completion", fake_failover)
    root = tmp_path / "repo"
    root.mkdir()
    return AgentRunner(ollama_base="https://integrate.api.nvidia.com", workspace_root=root)


def test_agent_loop_rejects_a_truncated_reply(tmp_path: Path, monkeypatch) -> None:
    runner = _runner_with_failover(tmp_path, monkeypatch, "length")
    with pytest.raises(TruncatedResponseError):
        asyncio.run(runner._chat_text("meta/llama-3.3-70b-instruct",
                                      [{"role": "user", "content": "plan"}]))


def test_agent_loop_passes_a_complete_reply(tmp_path: Path, monkeypatch) -> None:
    runner = _runner_with_failover(tmp_path, monkeypatch, "stop")
    out = asyncio.run(runner._chat_text("meta/llama-3.3-70b-instruct",
                                        [{"role": "user", "content": "plan"}]))
    assert out == '{"steps": ['


class _FakeSDK:
    """Stands in for anthropic.AsyncAnthropic / AsyncAnthropicBedrock."""

    stop_reason = "max_tokens"

    def __init__(self, *a, **k) -> None:
        async def create(**kwargs):
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text='{"steps": [')],
                stop_reason=self.stop_reason,
                usage=SimpleNamespace(input_tokens=1, output_tokens=1),
            )
        self.messages = SimpleNamespace(create=create)


def _sdk_runner(tmp_path: Path, monkeypatch) -> AgentRunner:
    """A runner whose paid-SDK path returns a truncated reply, and whose failover
    fallback would return a complete one: if the SDK path swallowed the
    truncation and fell back, the call would 'succeed' with the fallback text."""
    import anthropic
    monkeypatch.setenv("ALLOW_PAID_BRAIN", "true")
    monkeypatch.setattr(anthropic, "AsyncAnthropic", _FakeSDK)
    monkeypatch.setattr(anthropic, "AsyncAnthropicBedrock", _FakeSDK)
    return _runner_with_failover(tmp_path, monkeypatch, "stop")


def test_anthropic_sdk_truncation_is_not_swallowed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    runner = _sdk_runner(tmp_path, monkeypatch)
    with pytest.raises(TruncatedResponseError):
        asyncio.run(runner._chat_text("claude-opus-5-5", [{"role": "user", "content": "plan"}]))


def test_bedrock_sdk_truncation_is_not_swallowed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test-access")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("BEDROCK_DISABLED", "false")  # operator opted into Bedrock
    runner = _sdk_runner(tmp_path, monkeypatch)
    with pytest.raises(TruncatedResponseError):
        asyncio.run(runner._chat_text("claude-opus-5-5", [{"role": "user", "content": "plan"}]))


# ── A content filter or refusal ends the reply ───────────────────────────────

def _filtered_runner(tmp_path: Path, monkeypatch, reason: str) -> tuple[AgentRunner, list[dict]]:
    """A runner whose brain always answers with a reply stopped for *reason*; every call is recorded."""
    import packages.ai.failover_client as fc

    calls: list[dict] = []

    async def fake_failover(payload, *, timeout_sec, role=None):
        calls.append(payload)
        return SimpleNamespace(text='{"tool": "finish", "args": {"reason": "half an answer"}}', model="m",
                               prompt_tokens=1, completion_tokens=1, latency_ms=5, finish_reason=reason)

    monkeypatch.setattr(fc, "failover_chat_completion", fake_failover)
    root = tmp_path / "repo"
    root.mkdir()
    return AgentRunner(ollama_base="https://integrate.api.nvidia.com", workspace_root=root), calls


@pytest.mark.parametrize("reason", ["content_filter", "refusal", "SAFETY"])
def test_a_filtered_reply_raises_after_one_call(tmp_path: Path, monkeypatch, reason: str) -> None:
    runner, calls = _filtered_runner(tmp_path, monkeypatch, reason)
    with pytest.raises(FilteredResponseError) as caught:
        asyncio.run(runner._chat_text("m", [{"role": "user", "content": "plan"}]))
    assert reason in str(caught.value) and "half an answer" not in str(caught.value)
    assert len(calls) == 1  # the larger-budget retry is only for truncation


def test_a_filtered_reply_fails_the_step_after_one_call(tmp_path: Path, monkeypatch) -> None:
    runner, calls = _filtered_runner(tmp_path, monkeypatch, "content_filter")
    result = asyncio.run(runner._execute_step(
        goal="look around", step={"id": 1, "description": "look", "files": [], "type": "analyze"},
        requested_model=None,
    ))
    assert result["status"] == "failed" and result["outage"] is False
    assert "content_filter" in result["issues"][0] and "after 1 attempts" in result["issues"][0]
    assert len(calls) == 1


def test_anthropic_sdk_refusal_is_not_swallowed(tmp_path: Path, monkeypatch) -> None:
    """A refusal on the paid SDK path fails too; it does not fall back to another brain."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(_FakeSDK, "stop_reason", "refusal")
    runner = _sdk_runner(tmp_path, monkeypatch)
    with pytest.raises(FilteredResponseError):
        asyncio.run(runner._chat_text("claude-opus-5-5", [{"role": "user", "content": "plan"}]))


def _filtered_role_runner(tmp_path: Path, role: str, replies: list[str]) -> tuple[AgentRunner, list[str | None]]:
    """A runner that answers with *replies* in turn, except that a filter stops every call as *role*."""
    from agent.truncation_guard import require_complete

    root = tmp_path / "repo"
    root.mkdir()
    (root / "notes.txt").write_text("old text\n", encoding="utf-8")
    runner, roles, queue = AgentRunner(ollama_base="http://localhost:11434", workspace_root=root), [], iter(replies)

    async def chat_text(model, messages, role_=None, **kwargs):
        asked = kwargs.get("role", role_)
        roles.append(asked)
        if asked == role:
            require_complete("content_filter")
        return next(queue)

    runner._chat_text = chat_text  # type: ignore[method-assign]
    return runner, roles


_PLAN = '{"goal":"Update notes","steps":[{"id":1,"description":"Replace notes","files":["notes.txt"],"type":"edit"}]}'
_EDIT = [_PLAN, '{"tool":"finish","args":{"reason":"done"}}', "FILE: notes.txt\nACTION: replace\n```text\nnew text\n```"]


def test_a_filtered_verifier_is_not_asked_again(tmp_path: Path) -> None:
    runner, roles = _filtered_role_runner(tmp_path, "verifier", _EDIT)
    result = asyncio.run(runner.run(instruction="Update notes", history=[], requested_model=None,
                                    auto_commit=False, max_steps=3))
    step = result["steps"][0]
    assert step["status"] == "failed" and step["failure_phase"] == "verification"
    assert "content_filter" in step["issues"][0] and roles.count("verifier") == 1


def test_a_filtered_judge_is_not_asked_again_and_says_why(tmp_path: Path) -> None:
    runner, roles = _filtered_role_runner(tmp_path, "judge", [*_EDIT, '{"status":"pass","issues":[]}'])
    result = asyncio.run(runner.run(instruction="Update notes", history=[], requested_model=None,
                                    auto_commit=False, max_steps=3))
    assert result["judge"]["verdict"] == "BLOCKED" and "content_filter" in result["judge"]["notes"]
    assert roles.count("judge") == 1
