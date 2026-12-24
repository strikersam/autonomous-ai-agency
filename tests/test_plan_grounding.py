"""The planner is told where the task's words are in the code, and broken tool calls are read or repaired."""
from __future__ import annotations

import json
import subprocess
from unittest.mock import AsyncMock

import pytest

from agent import json_replies
from agent.loop import AgentRunner
from agent.plan_grounding import grounding_block, phrases, places
from agent.prompts import build_planning_prompt

ALERT = "Fix alert: Agency tick error: cycle exceeded 300s and was cancelled"
LINE = 'log.error("Agency tick error: cycle exceeded %ds and was cancelled", limit)'


def _repo(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for args in (["init", "-q"], ["add", "."]):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)  # nosec - constant argv
    return root


def test_an_alert_is_traced_to_the_line_that_logs_it(tmp_path):
    root = _repo(tmp_path, {"agent/agency.py": f"x = 1\n{LINE}\n", "tests/test_a.py": f"# {LINE}\n",
                            "docs/changelog.md": LINE})
    assert places(root, ALERT) == [f"agent/agency.py:2: {LINE}"]
    assert "agent/agency.py:2" in grounding_block(root, ALERT)


def test_words_found_everywhere_or_nowhere_give_no_hint(tmp_path):
    root = _repo(tmp_path, {f"m{i}.py": "for local-llm-server\n" for i in range(9)})
    assert grounding_block(root, "Evaluate this for local-llm-server") == ""
    assert grounding_block(root, "Something the project never says") == ""
    assert grounding_block(tmp_path / "missing", ALERT) == ""


def test_task_text_is_never_read_as_a_git_option_or_pattern(tmp_path):
    root = _repo(tmp_path, {"a.py": "plain text here\n"})
    assert places(root, "--open-files-in-pager=touch pwned now\n.* .* .* .* .*") == []
    assert not (root / "pwned").exists()
    assert len(phrases("many words here, " * 5000)) == 1


async def test_the_planner_sees_the_hint(tmp_path):
    runner = AgentRunner(ollama_base="http://localhost:1",
                         workspace_root=_repo(tmp_path, {"agent/agency.py": LINE}))
    runner._chat_json = AsyncMock(return_value={
        "goal": "g", "steps": [{"id": 1, "description": "d", "files": [], "type": "edit"}]})
    await runner._generate_plan(ALERT, [], None, 30)
    messages = runner._chat_json.await_args.args[1]
    assert messages[-1]["role"] == "user" and "agent/agency.py:1" in messages[-1]["content"]


def test_the_planner_is_asked_for_few_steps():
    assert "Use the fewest steps" in build_planning_prompt("x", [])[0]["content"]


CALL = {"tool": "run_code", "args": {"code": "r = {'a': \"}\"}\nresult = r"}}


@pytest.mark.parametrize("tail", ['"}', "", ', {"tool": "finish", "args": {}}'])
def test_a_call_with_a_broken_end_is_read_as_it_is(tail):
    broken = json.dumps(CALL)[:-1] + tail
    assert json_replies.first_tool_call(broken) == CALL


@pytest.mark.parametrize("raw", [
    '{"tool": "write_file", "args": {"path": "a.py", "content": "half',
    '{"tool": "write_file", "args": {"path": "a.py", "content": "x"',
    '{"args": {"path": "a.py"}', '{"path": {"a": 1}', "no json", "",
])
def test_a_cut_off_or_nameless_call_is_not_guessed(raw):
    assert json_replies.first_tool_call(raw) is None


async def test_a_broken_call_costs_no_model_call_and_a_repair_is_no_order(tmp_path):
    runner = AgentRunner(ollama_base="http://localhost:1", workspace_root=tmp_path)
    runner._chat_text = AsyncMock(return_value=json.dumps(CALL)[:-1] + '"}')
    assert await runner._chat_json("m", [], role="executor") == CALL
    assert runner._chat_text.await_count == 1

    runner._chat_text = AsyncMock(side_effect=['{"tool": "run_code", "args": {"code": "x}}', json.dumps(CALL)])
    assert await runner._chat_json("m", [], role="executor") == CALL
    assert "Do not act on it" in runner._chat_text.await_args.args[1][0]["content"]


@pytest.mark.parametrize("rest", [', "args": {"cmd": "new"}', ', "args": {"cmd": "ne', ', "note": "x"'])
def test_a_call_that_goes_on_is_not_cut_short(rest):
    assert json_replies.first_tool_call('{"tool": "run_command", "args": {"cmd": "old"}' + rest) is None


def test_the_search_has_one_deadline_and_masks_secrets(tmp_path, monkeypatch):
    from agent import plan_grounding

    root = _repo(tmp_path, {"a.py": 'connect to the vault "ghp_' + "a1B2" * 9 + '"\n'})
    assert "ghp_a1B2" not in str(places(root, "connect to the vault")) and places(root, "connect to the vault")
    calls = []
    monkeypatch.setattr(plan_grounding, "_grep", lambda *a: calls.append(a) or [])
    monkeypatch.setattr(plan_grounding, "_SECONDS", 0.0)
    assert places(root, "one phrase here, another phrase here") == [] and calls == []


def test_windows_line_ends_and_git_colours_do_not_hide_the_place(tmp_path):
    root = _repo(tmp_path, {"agent/agency.py": LINE})
    subprocess.run(["git", "config", "color.ui", "always"], cwd=root, check=True)  # nosec - constant argv
    subprocess.run(["git", "config", "grep.column", "true"], cwd=root, check=True)  # nosec - constant argv
    assert places(root, "Agency tick error\r\nseen today") == [f"agent/agency.py:1: {LINE}"]


def test_files_the_agent_may_not_read_are_not_quoted(tmp_path):
    from agent.tools import WorkspaceTools

    root = _repo(tmp_path, {".aws/x.py": "the vault opens here\n", "ok.py": "the vault opens here\n"})
    assert places(root, "the vault opens here", WorkspaceTools(root).refusal) == ["ok.py:1: the vault opens here"]
