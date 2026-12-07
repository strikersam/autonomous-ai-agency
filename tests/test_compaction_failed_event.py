"""A failed context compaction is recorded on the session log, not just in the server log."""
from __future__ import annotations

import asyncio
from typing import Any

from agent.loop import AgentRunner
from agent.models import AgentEvent

LEAK = "prompt-text-that-must-not-leak"


class _Store:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    def append_event(self, session_id: str, event_type: str, payload: dict[str, Any]) -> None:
        AgentEvent(event_type=event_type, payload=payload, timestamp="t", position=0)
        self.events.append((session_id, event_type, payload))


def _runner(tmp_path) -> tuple[AgentRunner, _Store]:
    store = _Store()
    runner = AgentRunner(ollama_base="http://localhost:11434", workspace_root=tmp_path, session_store=store)
    return runner, store


def test_failed_compaction_logs_event_and_keeps_history(tmp_path):
    runner, store = _runner(tmp_path)

    async def boom(*_a, **_k):
        raise RuntimeError(LEAK)

    runner._chat_text = boom  # type: ignore[method-assign]
    history = [{"role": "user", "content": f"m{i}"} for i in range(5)]
    result = asyncio.run(runner._compact_history(history, None, "s1"))
    assert result is history
    assert store.events == [("s1", "compaction_failed", {"original_length": 5, "error_type": "RuntimeError"})]
    assert LEAK not in repr(store.events)


def test_successful_compaction_still_logs_compaction(tmp_path):
    runner, store = _runner(tmp_path)

    async def ok(*_a, **_k):
        return "summary"

    runner._chat_text = ok  # type: ignore[method-assign]
    history = [{"role": "user", "content": f"m{i}"} for i in range(5)]
    asyncio.run(runner._compact_history(history, None, "s1"))
    assert [kind for _, kind, _ in store.events] == ["compaction"]
