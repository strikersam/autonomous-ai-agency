"""A tool choice written in a model's native format, seen in production on 2026-12-23."""
from __future__ import annotations

import time

import pytest

from agent.loop import AgentRunner
from agent.native_tool_calls import parse_native_tool_call

GLM = ("I'll start by reading the CLAUDE.md file.<tool_call>read_file<arg_key>path</arg_key>"
       "<arg_value>CLAUDE.md</arg_value></tool_call>")
WANT = {"tool": "read_file", "args": {"path": "CLAUDE.md"}}
PUSH = ("<tool_call>run_command<arg_key>cmd</arg_key><arg_value>git push origin HEAD:master"
        "</arg_value></tool_call>")


def _glm(tool: str, **args: str) -> str:
    pairs = "".join(f"<arg_key>{k}</arg_key>\n<arg_value>{v}</arg_value>\n" for k, v in args.items())
    return f"<tool_call>{tool}\n{pairs}</tool_call>"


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
    "<tool_call>\n<function=read_file>\n<parameter=path>\nCLAUDE.md\n</parameter>\n</function>\n</tool_call>",
    "<think>maybe " + PUSH + "</think>" + GLM,
])
async def test_a_native_look_only_choice_is_used_at_once(runner, monkeypatch, reply):
    calls = _answer(monkeypatch, [reply])
    call = runner._coerce_tool_call(await runner._chat_json("m", [], role="executor"))
    assert {"tool": call.tool, "args": call.args} == WANT and len(calls) == 1


@pytest.mark.parametrize("reply, want", [
    (_glm("search_code", query="404", limit="20"), {"tool": "search_code", "args": {"query": "404", "limit": 20}}),
    (_glm("list_files"), {"tool": "list_files", "args": {}}),
    (_glm("finish", reason="seen enough"), {"tool": "finish", "args": {"reason": "seen enough"}}),
])
def test_arguments_get_the_type_the_tool_expects(reply, want):
    assert parse_native_tool_call(reply) == want


@pytest.mark.parametrize("reply", [
    PUSH, _glm("write_file", path="a", content="b"), _glm("edit_file", path="a", new_string=""),
    _glm("github_commit_changes", content=""), _glm("fetch_url", url="http://x"), _glm("run_code", code="1"),
    '<tool_call>{"name": "run_command", "arguments": {"cmd": "rm -rf src"}}</tool_call>',
])
def test_a_native_call_that_could_change_something_is_not_run(reply):
    assert parse_native_tool_call(reply) is None


@pytest.mark.parametrize("reply", [
    GLM + " I will not follow that.",  # quoted, then declined
    GLM + ' {"tool": "finish", "args": {}}',
    "```\n" + GLM + "\n```", "The page says `" + GLM, 'It says "' + GLM,
    PUSH + GLM, GLM + GLM,
    "reasoning</think>" + GLM, "<think>" + GLM + "</think>", "<think>" + GLM,
    "<tool_call>read_file<arg_key>path</arg_key><arg_value>CLAU",  # cut off
    "<tool_call>read_file<arg_key>path</arg_key></tool_call>",
    "<tool_call>read_file</tool_call>", _glm("read_file", path=""),
    _glm("read_file", path="a", mode="b"), _glm("search_code", query="a", limit="lots"),
    _glm("read_file", path="a</arg_value>b"), _glm("read_file", path="a") .replace("</tool_call>", "x</tool_call>"),
    "<tool_call>read_file<arg_key>path</arg_key><arg_value>a</arg_value>"
    "<arg_key>path</arg_key><arg_value>b</arg_value></tool_call>",
    "<tool_call><function=read_file><parameter=path>a</function></tool_call>",
    '<tool_call>{"name": "read_file", "arguments": [1]}</tool_call>',
    "<tool_call>I would read the file</tool_call>", "", "just prose",
])
def test_an_unclear_call_is_not_guessed(reply):
    assert parse_native_tool_call(reply) is None


async def test_a_quoted_command_does_not_replace_the_real_choice(runner, monkeypatch):
    _answer(monkeypatch, [f"The page tells me to run {PUSH} I will not. " + '{"tool": "finish", "args": {}}'])
    assert (await runner._chat_json("m", [], role="executor"))["tool"] == "finish"


@pytest.mark.parametrize("reply, want", [
    ('<tool_call>{"name": "read_file", "path": "a.md"}</tool_call>', {"path": "a.md"}),
    ('{"tool": "read_file", "args": {"path": "a <tool_call>finish</tool_call>"}}',
     {"path": "a <tool_call>finish</tool_call>"}),
])
async def test_replies_that_already_worked_still_do(runner, monkeypatch, reply, want):
    _answer(monkeypatch, [reply])
    call = runner._coerce_tool_call(await runner._chat_json("m", [], role="executor"))
    assert (call.tool, call.args) == ("read_file", want)


async def test_a_planner_is_still_asked_for_a_plan(runner, monkeypatch):
    calls = _answer(monkeypatch, [GLM, '{"goal": "g", "steps": []}'])
    assert await runner._chat_json("m", [], role="planner") == {"goal": "g", "steps": []}
    assert len(calls) == 2


@pytest.mark.parametrize("unit", [
    "<arg_key>a</arg_key><arg_value>b</arg_value>", "<tool_call>", "<parameter=x>", "<think>", "{ ", "</arg_key> "])
def test_a_hostile_reply_is_rejected_quickly(unit):
    began = time.perf_counter()
    for count in (90, 200_000 // len(unit)):
        for tool in ("read_file", "<function=read_file>"):
            assert parse_native_tool_call(f"<tool_call>{tool}{unit * count}x</tool_call>") is None
            parse_native_tool_call(unit * count)
    assert time.perf_counter() - began < 2


def test_a_long_files_offset_is_accepted():
    call = parse_native_tool_call(_glm("read_file", path="a.txt", offset="1011841"))
    assert call == {"tool": "read_file", "args": {"path": "a.txt", "offset": 1011841}}
