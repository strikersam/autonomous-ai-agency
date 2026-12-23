"""Production regression from 2026-12-23: the planner answered an alert task in prose.

``planning: Model did not return a JSON object after 4 attempts; last raw output:
'I need to investigate this platform alert ...'``. Every retry resent the identical
prompt, so the model was never told that its format was the problem.
"""
from __future__ import annotations

import pytest

from agent.loop import AgentRunner

PROSE = "I need to investigate this platform alert where the deploy failed."
PLAN = '{"goal": "g", "steps": []}'
ORIGINAL = [
    {"role": "system", "content": "Return ONLY JSON in this format: ..."},
    {"role": "user", "content": "Task:\nInvestigate the root cause of this platform alert"},
]


@pytest.fixture
def runner(tmp_path) -> AgentRunner:
    return AgentRunner(ollama_base="http://localhost:1", workspace_root=str(tmp_path))


def _script(monkeypatch: pytest.MonkeyPatch, replies: list[str]) -> list[list[dict]]:
    calls: list[list[dict]] = []
    queue = iter(replies)

    async def _fake_chat_text(self, model, messages, role=None):  # noqa: ANN001
        calls.append(list(messages))
        return next(queue)

    monkeypatch.setattr(AgentRunner, "_chat_text", _fake_chat_text)
    return calls


async def test_prose_reply_is_re_asked_with_the_format_error_named(runner, monkeypatch):
    calls = _script(monkeypatch, [PROSE, PLAN])
    assert await runner._chat_json("m", ORIGINAL) == {"goal": "g", "steps": []}
    assert calls[1][:2] == ORIGINAL  # the task and the schema are still there
    assert calls[1][2] == {"role": "assistant", "content": PROSE}
    assert calls[1][3]["role"] == "user" and "JSON object" in calls[1][3]["content"]


async def test_repeated_prose_does_not_grow_the_prompt(runner, monkeypatch):
    calls = _script(monkeypatch, [PROSE * 100] * 4)
    with pytest.raises(ValueError, match="after 4 attempts"):
        await runner._chat_json("m", ORIGINAL)
    assert [len(c) for c in calls] == [2, 4, 4, 4]
    assert all(len(c[2]["content"]) <= 2000 for c in calls[1:])
    assert len(ORIGINAL) == 2


async def test_empty_reply_re_asks_the_original_question(runner, monkeypatch):
    calls = _script(monkeypatch, ["", PLAN])
    await runner._chat_json("m", ORIGINAL)
    assert calls[1] == ORIGINAL


async def test_prose_with_a_brace_keeps_the_task(runner, monkeypatch):
    calls = _script(monkeypatch, ["I need to look at {service} first.", PLAN])
    await runner._chat_json("m", ORIGINAL)
    assert calls[1][:2] == ORIGINAL


@pytest.mark.parametrize("reply", ["<think>Let me look.</think>", "<think>Let me look"])
async def test_think_only_reply_is_not_echoed_back(runner, monkeypatch, reply):
    calls = _script(monkeypatch, [reply, PLAN])
    await runner._chat_json("m", ORIGINAL)
    assert calls[1] == ORIGINAL


async def test_malformed_json_is_still_reformatted(runner, monkeypatch):
    broken = '{"goal": "g", "steps": [}'
    calls = _script(monkeypatch, [broken, PLAN])
    await runner._chat_json("m", ORIGINAL)
    assert calls[1][-1] == {"role": "user", "content": broken}
