"""The agent is told when read_file returned only part of a file (issue #2301, item 4)."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

import pytest

from agent.context_manager import ContextManager
from agent.loop import AgentRunner
from agent.partial_read import has_notice, read_window

LIMIT = 12_000
PASS = {"status": "pass", "issues": [], "confidence": 0.9}


def _text(size: int) -> str:
    """*size* characters in which every position can be told apart."""
    return "".join(f"{i:07d}\n" for i in range(size // 8 + 1))[:size]


def _runner(tmp_path: Path, size: int) -> tuple[AgentRunner, Path, str]:
    root = tmp_path / "repo"
    root.mkdir()
    text = _text(size)
    (root / "a.txt").write_text(text, encoding="utf-8")
    return AgentRunner(ollama_base="http://localhost:11434", workspace_root=root), root, text


def _read(runner: AgentRunner, **args: Any) -> str:
    return asyncio.run(runner._run_tool("read_file", {"path": "a.txt", **args}))


@pytest.mark.parametrize("size", [0, 1, LIMIT - 1, LIMIT])
def test_a_file_that_fits_is_unchanged(tmp_path, size):
    runner, _, text = _runner(tmp_path, size)
    assert _read(runner) == text
    assert _read(runner, max_chars=size + 1) == text


@pytest.mark.parametrize("size", [LIMIT + 1, 30_000])
def test_a_longer_file_says_so(tmp_path, size):
    runner, _, text = _runner(tmp_path, size)
    notice, _, body = _read(runner).partition("\n")
    assert body and text.startswith(body)
    assert f"{len(body)} of {size} characters shown" in notice
    assert f'"offset": {len(body)}' in notice
    assert len(notice) + 1 + len(body) <= LIMIT


def test_following_the_notice_reads_the_whole_file(tmp_path):
    runner, _, text = _runner(tmp_path, 30_000)
    parts, offset = [], 0
    for _ in range(5):
        notice, _, body = _read(runner, offset=offset).partition("\n")
        parts.append(body)
        following = re.search(r'"offset": (\d+)', notice)
        if following is None:
            break
        offset = int(following[1])
    assert "This is the end of the file." in notice
    assert "".join(parts) == text


def test_the_notice_survives_the_observation_cap(tmp_path):
    """The context manager shortens long results at the end; nothing the notice names may be lost."""
    runner, _, _ = _runner(tmp_path, 30_000)
    result = _read(runner)
    shown = ContextManager().mask_observations([{"tool": "read_file", "args": {}, "result": result}])[0]["result"]
    assert shown == result


def test_an_explicit_max_chars_is_honoured(tmp_path):
    runner, _, text = _runner(tmp_path, 30_000)
    notice, _, body = _read(runner, max_chars=100).partition("\n")
    assert body == text[:100] and "100 of 30000 characters shown" in notice


@pytest.mark.parametrize("cap, limit", [(12_000, 20_000), (12_000, 11_900), (12_000, 30_000), (1000, 5000)])
def test_more_than_the_model_can_see_is_never_claimed(tmp_path, monkeypatch, cap, limit):
    from packages.config import settings

    monkeypatch.setattr(settings, "agent_observation_max_chars_raw", str(cap))
    runner, _, text = _runner(tmp_path, 30_000)
    result = _read(runner, max_chars=limit)
    notice, _, body = result.partition("\n")
    assert len(result) <= cap and body and text.startswith(body) and f'"offset": {len(body)}' in notice


@pytest.mark.parametrize("bad", ["x", -5, None, 0, float("inf")])
def test_a_bad_number_means_the_default(tmp_path, bad):
    runner, _, _ = _runner(tmp_path, 30_000)
    assert _read(runner, max_chars=bad, offset=bad) == _read(runner)


def test_an_offset_past_the_end_says_so(tmp_path):
    runner, _, _ = _runner(tmp_path, 500)
    result = _read(runner, offset=900)
    assert result.startswith("[partial read: 0 of 500 characters shown") and "the end of the file" in result


def test_other_readers_are_unchanged(tmp_path):
    runner, _, text = _runner(tmp_path, 30_000)
    assert runner._safe_read("a.txt") == text
    assert runner._safe_read("a.txt", 100) == text[:100]
    assert runner.tools.read_file("a.txt") == text[:LIMIT]


def test_a_sandbox_read_is_passed_on_and_can_continue(tmp_path):
    runner, _, _ = _runner(tmp_path, 10)
    text, seen = _text(30_000), []

    class Sandbox:
        async def call_tool(self, _name: str, args: dict[str, Any]) -> str:
            seen.append(args)
            return text

    runner._mcp = Sandbox()
    assert _read(runner) == text  # as before: the context manager adds its own marker
    assert _read(runner, offset=29_000).partition("\n")[2] == text[29_000:]
    assert all(args == {"path": "a.txt"} for args in seen)


# ── The notice never reaches a file ──────────────────────────────────────────

def _drive(runner: AgentRunner, tool: str, args: dict[str, Any], monkeypatch) -> dict[str, Any]:
    """One step in which the executor picks *tool*; the Verifier would pass anything."""
    selections = iter([{"tool": tool, "args": args}, {"tool": "finish", "args": {"reason": "done"}}])

    async def fake_chat_json(_self: object, _model: str, messages: list, role: str | None = None) -> dict[str, Any]:
        verifying = str(messages[0].get("content", "")).startswith("Check syntax and logic")
        return PASS if verifying else next(selections)

    monkeypatch.setattr(AgentRunner, "_chat_json", fake_chat_json)
    return asyncio.run(runner._execute_step(
        goal="tidy", step={"id": 1, "description": "edit", "files": [], "type": "analyze"}, requested_model=None))


@pytest.mark.parametrize("tool, key", [("write_file", "content"), ("apply_diff", "new_content"),
                                       ("edit_file", "new_string")])
def test_content_copied_with_the_notice_is_not_written(tmp_path, monkeypatch, tool, key):
    runner, root, text = _runner(tmp_path, 30_000)
    args = {"path": "a.txt", key: _read(runner)}
    if tool == "edit_file":
        args["old_string"] = "0000001\n"
    result = _drive(runner, tool, args, monkeypatch)
    assert (root / "a.txt").read_text(encoding="utf-8") == text
    assert "not part of the file" in str(result["observations"])
    assert result["changed_files"] == []


def test_editing_a_file_that_is_longer_than_one_read(tmp_path, monkeypatch):
    """The write gate reads the file through the same dispatcher; it must get the plain text."""
    runner, root, text = _runner(tmp_path, 30_000)
    result = _drive(runner, "edit_file",
                    {"path": "a.txt", "old_string": "0003000\n", "new_string": "changed\n"}, monkeypatch)
    assert result["changed_files"] == ["a.txt"]
    assert (root / "a.txt").read_text(encoding="utf-8") == text.replace("0003000\n", "changed\n")


def test_the_check_does_not_match_its_own_source():
    source = Path(read_window.__code__.co_filename).read_text(encoding="utf-8")
    assert not has_notice(source) and has_notice(read_window("x" * 20_000))


def test_the_prompt_names_the_offset(tmp_path):
    from agent.code_mode import tool_signatures
    from agent.prompts import build_tool_prompt

    prompt = str(build_tool_prompt(goal="g", step={"id": 1, "description": "d", "files": []},
                                   observations=[], remaining_calls=3)[0]["content"])
    assert tool_signatures(prompt)["read_file"] == ["path", "offset"]


@pytest.mark.parametrize("cap", [1000, 4000, 12_000, 50_000])
def test_following_the_notice_skips_nothing_the_model_did_not_see(monkeypatch, cap):
    import re

    from agent.context_manager import ContextManager
    from agent.partial_read import read_window
    from packages.config import settings

    monkeypatch.setattr(settings, "agent_observation_max_chars_raw", str(cap))
    text, got, offset = "".join(f"{n:06d}é" for n in range(4300)), "", 0
    while offset < len(text):
        result = read_window(text, offset, seen=settings.agent_observation_max_chars)
        shown = ContextManager()._cap_recent({"result": result})["result"]
        assert shown == result  # the context manager had nothing left to cut
        head, body = shown.split("\n", 1)
        got += body
        following = re.search(r'"offset": (\d+)', head)
        offset = int(following[1]) if following else len(text)
        assert offset == len(got)
    assert got == text


@pytest.mark.parametrize("size, read", [
    (999_999, True), (2_000_000, True), (2_000_001, False), (7_999_999, False), (8_400_000, False), (10_000_000, False)])
def test_the_edit_preview_gets_the_whole_file_or_none(tmp_path, monkeypatch, size, read):
    from agent.write_gate import PreviewUnavailable, _host_text
    from packages.config import settings

    for cap in ("1000", "12000", "50000"):
        monkeypatch.setattr(settings, "agent_observation_max_chars_raw", cap)
        runner = AgentRunner(ollama_base="http://localhost:1", workspace_root=str(tmp_path))
        (tmp_path / "a.txt").write_text("x" * size, encoding="utf-8")
        if read:
            assert asyncio.run(_host_text(runner, "a.txt")) == "x" * size
        else:
            with pytest.raises(PreviewUnavailable):
                asyncio.run(_host_text(runner, "a.txt"))


@pytest.mark.parametrize("asked", [2_000_001, 5_000_000, "3000000"])
def test_a_model_cannot_ask_for_more_than_it_can_see(tmp_path, asked):
    runner, _, _ = _runner(tmp_path, 2_500_000)
    assert len(_read(runner, max_chars=asked)) <= LIMIT


def test_a_partial_text_is_never_a_whole_file():
    from agent.partial_read import read_window
    from agent.write_gate import PreviewUnavailable, _whole_text

    with pytest.raises(PreviewUnavailable):
        _whole_text(read_window("x" * 30_000))
