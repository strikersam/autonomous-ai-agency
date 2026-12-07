"""Hallucinated MCP-namespaced tool names and a one-shot retry after a max_tokens cut-off."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.loop import AgentRunner
from agent.models import ToolCall
from agent.truncation_guard import TruncatedResponseError


@pytest.mark.parametrize(
    "raw",
    ["mcp.container.run_command", "mcp/container/run_command", "mcp:run_command", " run_command "],
)
def test_namespaced_tool_name_maps_to_real_tool(raw: str) -> None:
    assert ToolCall(tool=raw, args={}).tool == "run_command"


def test_unmappable_tool_name_still_rejected() -> None:
    with pytest.raises(ValueError, match="unknown tool"):
        ToolCall(tool="mcp_container", args={})


def _runner(tmp_path: Path) -> AgentRunner:
    root = tmp_path / "repo"
    root.mkdir()
    return AgentRunner(ollama_base="https://integrate.api.nvidia.com", workspace_root=root)


def _patch_failover(monkeypatch, reasons: list[str]) -> list[int]:
    import packages.ai.failover_client as fc

    budgets: list[int] = []

    async def fake(payload, *, timeout_sec, role=None):
        budgets.append(payload["max_tokens"])
        return SimpleNamespace(
            text="x", model=payload["model"], prompt_tokens=1, completion_tokens=1,
            latency_ms=1, finish_reason=reasons[len(budgets) - 1],
        )

    monkeypatch.setattr(fc, "failover_chat_completion", fake)
    return budgets


def test_truncated_reply_is_retried_once_with_double_budget(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_MAX_OUTPUT_TOKENS", "2048")
    budgets = _patch_failover(monkeypatch, ["MAX_TOKENS", "stop"])
    out = asyncio.run(_runner(tmp_path)._chat_text("m", [{"role": "user", "content": "hi"}]))
    assert out == "x"
    assert budgets == [2048, 8192]


def test_still_truncated_after_retry_raises(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_MAX_OUTPUT_TOKENS", "2048")
    budgets = _patch_failover(monkeypatch, ["length", "length"])
    with pytest.raises(TruncatedResponseError):
        asyncio.run(_runner(tmp_path)._chat_text("m", [{"role": "user", "content": "hi"}]))
    assert len(budgets) == 2  # exactly one retry, never a loop


def test_truncated_first_call_is_charged_to_the_session_budget(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_MAX_OUTPUT_TOKENS", "2048")
    _patch_failover(monkeypatch, ["MAX_TOKENS", "stop"])
    runner = _runner(tmp_path)
    charged: list[tuple[int, int]] = []
    runner._record_tokens = lambda sid, pt, ct, model=None: charged.append((pt, ct))  # type: ignore[method-assign]
    asyncio.run(runner._chat_text("m", [{"role": "user", "content": "hi"}]))
    assert len(charged) == 2  # the cut-off call and the retry
