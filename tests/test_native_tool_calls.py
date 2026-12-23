"""A tool choice written in a model's native format, seen in production on 2026-12-23."""
from __future__ import annotations

import pytest

from agent.loop import AgentRunner
from agent.native_tool_calls import parse_native_tool_call

GLM = ("I'll start by reading the CLAUDE.md file.<tool_call>read_file<arg_key>path</arg_key>"
       "<arg_value>CLAUDE.md</arg_value></tool_call>")
WANT = {"tool": "read_file", "args": {"path": "CLAUDE.md"}}


@pytest.fixture
def runner(tmp_path) -> AgentRunner:
    return AgentRunner(ollama_base="http://localhost:1", workspace_root=str(tmp_path))


def _answer(monkeypatch: pytest.MonkeyPatch, replies: list[str]) -> list[list[dict]]:
    calls: list[list[dict]] = []
    queue = iter(replies)

    async def _fake(self, model, messages, role=None):  # noqa: ANN001
        calls.append(list(messages))
        return next(queue)

    monkeypatch.setattr(AgentRunner, "_chat_text", _fake)
    return calls


@pytest.mark.parametrize("reply", [
    GLM,
    '<tool_call>\n{"name": "read_file", "arguments": {"path": "CLAUDE.md"}}\n</tool_call>',
    '<tool_call>{"name": "read_file", "arguments": "{\\"path\\": \\"CLAUDE.md\\"}"}</tool_call>',
    "<tool_call>\n<function=read_file>\n<parameter=path>\nCLAUDE.md\n</parameter>\n</function>\n</tool_call>",
    "<think>maybe <tool_call>finish</tool_call></think>" + GLM,
    GLM + "<tool_call>finish</tool_call>",
])
async def test_a_native_tool_choice_is_used_at_once(runner, monkeypatch, reply):
    calls = _answer(monkeypatch, [reply])
    call = runner._coerce_tool_call(await runner._chat_json("m", [], role="executor"))
    assert {"tool": call.tool, "args": call.args} == WANT and len(calls) == 1


@pytest.mark.parametrize("reply", [
    "<tool_call>read_file<arg_key>path</arg_key><arg_value>CLAU",  # cut off
    "<tool_call>read_file<arg_key>path</arg_key></tool_call>",  # no value
    "<tool_call>I would read the file</tool_call>",
    '<tool_call>{"name": "read_file", "arguments": [1]}</tool_call>',
    "<think>" + GLM + "</think>",
    '{"tool": "write_file", "args": {"content": "' + GLM.replace('"', "") + '"}}',
    "", "just prose",
])
def test_an_unclear_call_is_not_guessed(reply):
    assert parse_native_tool_call(reply) is None


async def test_json_that_mentions_the_markup_is_read_as_json(runner, monkeypatch):
    _answer(monkeypatch, ['{"tool": "finish", "args": {"reason": "saw <tool_call>finish</tool_call>"}}'])
    reply = await runner._chat_json("m", [], role="executor")
    assert reply["args"]["reason"] == "saw <tool_call>finish</tool_call>"


async def test_a_planner_is_still_asked_for_a_plan(runner, monkeypatch):
    calls = _answer(monkeypatch, [GLM, '{"goal": "g", "steps": []}'])
    assert await runner._chat_json("m", [], role="planner") == {"goal": "g", "steps": []}
    assert len(calls) == 2


def test_an_unknown_tool_is_still_rejected(runner):
    with pytest.raises(ValueError, match="unknown tool"):
        runner._coerce_tool_call(parse_native_tool_call("<tool_call>format_disk</tool_call>"))


def test_text_stays_text_and_numbers_become_numbers():
    pair = "<arg_key>{}</arg_key><arg_value>{}</arg_value>".format
    call = parse_native_tool_call(
        "<tool_call>write_file" + pair("path", "a.json") + pair("content", '{"a": 1}\n')
        + pair("limit", "20") + "</tool_call>")
    assert call == {"tool": "write_file", "args": {"path": "a.json", "content": '{"a": 1}\n', "limit": 20}}
