"""A plan step changes a real file, by a small edit, built on the file as it is now.

Production 2026-12-23: every task that wrote code failed on one of these. Plans named
``<module identified in steps 2-3>``; a reply naming ``/app/log_watcher.py`` ended the step;
CHANGELOG.md (1.5 million characters) had to be returned whole in a 4,000-token reply; and
``append`` read only its first 200,000 characters, so it would have cut off the rest.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from agent import step_files
from agent.loop import AgentRunner
from agent.prompts import build_execution_prompt, build_planning_prompt, build_verification_prompt

FINISH = {"tool": "finish", "args": {"reason": "done"}}
PASS = {"status": "pass", "issues": []}
EDIT = "FILE: {path}\nACTION: edit\n<<<<<<< SEARCH\n{old}\n=======\n{new}\n>>>>>>> REPLACE"


class Model:
    """Scripted brain: tool choices, the file question, verdicts and text replies."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, texts: list[str] = (), files: Any = None,
                 tools: list[dict] = (), verdict: dict | None = None) -> None:
        self.texts, self.tools = list(texts), list(tools)
        self.files, self.verdict = files, verdict or PASS
        self.prompts: list[str] = []
        self.asked = 0
        this = self

        async def chat_json(_self: object, _model: str, messages: list, role: str | None = None) -> dict:
            head = str(messages[0]["content"])
            if head.startswith("Check syntax and logic"):
                this.prompts.append(messages[1]["content"])
                return this.verdict
            if head.startswith("Name the files"):
                this.asked += 1
                this.prompts.append(messages[1]["content"])
                if isinstance(this.files, Exception):
                    raise this.files
                return {"files": this.files or []}
            return this.tools.pop(0) if this.tools else FINISH

        async def chat_text(_self: object, _model: str, messages: list, role: str | None = None) -> str:
            this.prompts.append(messages[-1]["content"])
            return this.texts.pop(0)

        monkeypatch.setattr(AgentRunner, "_chat_json", chat_json)
        monkeypatch.setattr(AgentRunner, "_chat_text", chat_text)


def _runner(tmp_path: Path, **files: str) -> tuple[AgentRunner, Path]:
    root = tmp_path / "repo"
    root.mkdir()
    for name, text in {"notes.txt": "one\ntwo\n", **files}.items():
        (root / name).write_text(text, encoding="utf-8")
    return AgentRunner(ollama_base="http://localhost:11434", workspace_root=root), root


def _step(runner: AgentRunner, files: list[str], kind: str = "edit") -> dict[str, Any]:
    step = {"id": 5, "description": "apply the fix", "files": files, "type": kind}
    return asyncio.run(runner._execute_step(goal="fix it", step=step, requested_model=None))


# ── which file ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", [
    "<module identified in steps 2-3>", "<package>/ chosen in step 4", "tests/", "TBD", "", "src/*.py",
    "the file from step 2"])
def test_a_description_is_not_a_file(tmp_path: Path, name: str) -> None:
    assert step_files.is_placeholder(name, tmp_path)


def test_real_names_are_kept_even_when_unusual(tmp_path: Path) -> None:
    (tmp_path / "my notes.txt").write_text("x")
    names = ["agent/loop.py", "my notes.txt", "app/[id]/page.tsx", ".gitignore", "Makefile", "new/file.py"]
    assert step_files.real_targets(names, tmp_path) == names


def test_known_roots_are_removed_and_nothing_else_is(tmp_path: Path) -> None:
    for named in ("/app/a/b.py", "/home/user/repo/a/b.py", f"{tmp_path.as_posix()}/a/b.py", "`./a/b.py`"):
        assert step_files.repo_relative(named, tmp_path) == "a/b.py"
    for outside in ("/etc/passwd", "../x.py", "/application/x.py", "/app/../etc/passwd"):
        assert not step_files.repo_relative(outside, tmp_path).startswith("a/")
        with pytest.raises(ValueError, match="traversal"):
            AgentRunner(ollama_base="http://x", workspace_root=tmp_path).tools._resolve_path(
                step_files.repo_relative(outside, tmp_path))


def test_a_placeholder_is_resolved_from_what_earlier_steps_found(tmp_path, monkeypatch) -> None:
    runner, root = _runner(tmp_path)
    runner._earlier_steps = [{"step_id": 2, "description": "find it", "status": "applied",
                              "observations": [{"tool": "finish", "result": "the module is notes.txt"}]}]
    model = Model(monkeypatch, [EDIT.format(path="notes.txt", old="two", new="2")], files=["notes.txt"])
    result = _step(runner, ["<module identified in steps 2-3>"])
    assert result["status"] == "applied" and result["changed_files"] == ["notes.txt"]
    assert (root / "notes.txt").read_text() == "one\n2\n"
    assert "the module is notes.txt" in model.prompts[0]


@pytest.mark.parametrize("answer", [[], ["<still unknown>"], ValueError("not JSON")])
def test_a_step_nobody_can_place_writes_nothing_and_is_not_done(tmp_path, monkeypatch, answer) -> None:
    runner, root = _runner(tmp_path)
    Model(monkeypatch, files=answer)
    result = _step(runner, ["<module>"], "create")
    assert result["status"] == "skipped" and not result["changed_files"]
    assert [p.name for p in root.iterdir() if p.is_file()] == ["notes.txt"]


def test_an_outage_while_asking_is_still_an_outage(tmp_path, monkeypatch) -> None:
    runner, _ = _runner(tmp_path)
    Model(monkeypatch, files=RuntimeError("All brain providers exhausted"))
    with pytest.raises(RuntimeError, match="exhausted"):
        _step(runner, ["<module>"])


def test_a_reply_naming_the_app_folder_means_the_target(tmp_path, monkeypatch) -> None:
    for number, base in enumerate(("/app/", "/workspace/repo/")):
        home = tmp_path / str(number)
        home.mkdir()
        runner, root = _runner(home)
        Model(monkeypatch, [f"FILE: {base}notes.txt\nACTION: replace\n```text\nnew\n```"])
        assert _step(runner, ["/app/notes.txt"])["status"] == "applied"
        assert (root / "notes.txt").read_text() == "new\n"


def test_tool_paths_under_the_app_folder_are_read(tmp_path, monkeypatch) -> None:
    runner, _ = _runner(tmp_path)
    Model(monkeypatch, tools=[{"tool": "read_file", "args": {"path": "/app/notes.txt"}}])
    result = _step(runner, [], "analyze")
    assert result["observations"][0]["result"] == "one\ntwo\n"


def test_a_file_the_tool_loop_already_changed_is_not_written_again(tmp_path, monkeypatch) -> None:
    runner, root = _runner(tmp_path)
    Model(monkeypatch, tools=[{"tool": "edit_file", "args": {
        "path": "notes.txt", "old_string": "two", "new_string": "2"}}])  # no text reply is scripted
    result = _step(runner, ["notes.txt"])
    assert result["status"] == "applied" and result["changed_files"] == ["notes.txt"]
    assert (root / "notes.txt").read_text() == "one\n2\n"


def test_a_rejected_tool_edit_does_not_count_as_the_change(tmp_path, monkeypatch) -> None:
    runner, root = _runner(tmp_path)
    Model(monkeypatch, [EDIT.format(path="notes.txt", old="two", new="2")] * 5,
          tools=[{"tool": "edit_file", "args": {"path": "notes.txt", "old_string": "two", "new_string": "2"}}],
          verdict={"status": "fail", "issues": ["wrong"]})
    assert _step(runner, ["notes.txt"])["status"] == "failed"
    assert (root / "notes.txt").read_text() == "one\ntwo\n"


# ── how it is changed ────────────────────────────────────────────────────────

def test_a_huge_file_is_edited_in_place(tmp_path, monkeypatch) -> None:
    body = "# Changelog\n\n## Unreleased\n" + "".join(f"- entry {i}\n" for i in range(60_000))
    runner, root = _runner(tmp_path, **{"CHANGELOG.md": body})
    model = Model(monkeypatch, [EDIT.format(path="CHANGELOG.md", old="## Unreleased", new="## Unreleased\n- new")])
    assert _step(runner, ["CHANGELOG.md"])["status"] == "applied"
    assert (root / "CHANGELOG.md").read_text() == body.replace("## Unreleased\n", "## Unreleased\n- new\n")
    assert max(map(len, model.prompts)) < 40_000
    assert "+- new" in model.prompts[-1]  # the Verifier sees the change, not only the file's start


def test_append_keeps_the_whole_of_a_huge_file(tmp_path, monkeypatch) -> None:
    body = "line of text\n" * 40_000
    runner, root = _runner(tmp_path, **{"log.md": body})
    Model(monkeypatch, ["FILE: log.md\nACTION: append\n```text\nlast\n```"])
    assert _step(runner, ["log.md"])["status"] == "applied"
    assert (root / "log.md").read_text().startswith(body) and (root / "log.md").read_text().endswith("last\n")


def test_a_file_shown_in_part_is_never_replaced(tmp_path, monkeypatch) -> None:
    body = "line of text\n" * 4_000
    runner, root = _runner(tmp_path, **{"big.md": body})
    model = Model(monkeypatch, ["FILE: big.md\nACTION: replace\n```text\nshort\n```"] * 5)
    result = _step(runner, ["big.md"])
    assert result["status"] == "failed" and "too long to replace" in result["issues"][0]
    assert (root / "big.md").read_text() == body
    assert "too long to replace" in model.prompts[1]


@pytest.mark.parametrize("old,why", [("missing", "not in the file"), ("same", "more than once"), (" ", "is empty")])
def test_an_edit_that_cannot_be_placed_says_why(old: str, why: str) -> None:
    _, content, issue = step_files.apply_edit_reply(EDIT.format(path="a", old=old, new="x"), "same\nsame\n")
    assert content is None and why in issue


def test_edits_apply_in_order_and_incomplete_blocks_are_refused() -> None:
    first = EDIT.format(path="a.py", old="x = 1", new="x = 2")
    second = "\n<<<<<<< SEARCH\ny = 1\n=======\n>>>>>>> REPLACE"
    assert step_files.apply_edit_reply(first + second, "x = 1\ny = 1\nz = 1\n") == ("a.py", "x = 2\nz = 1\n", "")
    assert step_files.apply_edit_reply(first.replace(">>>>>>> REPLACE", ""), "x = 1\n")[1] is None


def test_an_edit_to_another_file_is_refused(tmp_path, monkeypatch) -> None:
    runner, root = _runner(tmp_path, **{"other.txt": "one\n"})
    Model(monkeypatch, [EDIT.format(path="other.txt", old="one", new="1")] * 5)
    assert _step(runner, ["notes.txt"])["status"] == "failed"
    assert (root / "other.txt").read_text() == "one\n"


def test_an_edit_builds_on_the_sandbox_copy(tmp_path, monkeypatch) -> None:
    runner, _ = _runner(tmp_path)
    box = {"notes.txt": "one\ntwo\nthree from step 1\n"}

    class Sandbox:
        async def call_tool(self, name: str, args: dict[str, Any]) -> str:
            if name == "read_file":
                return box[args["path"]]
            assert name == "apply_diff"
            box[args["path"]] = args["new_content"]
            return "ok"

    runner._mcp = Sandbox()
    Model(monkeypatch, [EDIT.format(path="notes.txt", old="two", new="2")])
    assert _step(runner, ["notes.txt"])["status"] == "applied"
    assert box["notes.txt"] == "one\n2\nthree from step 1\n"


# ── prompts ──────────────────────────────────────────────────────────────────

def test_prompts_show_the_file_and_cap_huge_tool_results() -> None:
    text = str(build_execution_prompt(
        goal="g", step={"id": 1}, target_file="a.py", context_items=[{"tool": "read_file", "result": "z" * 900_000}],
        feedback_issues=[], current_content="value = 41"))
    assert "value = 41" in text and "ACTION: edit" in text and len(text) < 20_000
    assert "never write a description" in build_planning_prompt("t", [])[0]["content"]


def test_the_verifier_reads_a_short_file_whole_and_a_long_one_as_a_diff() -> None:
    def view(old: str, new: str) -> str:
        return build_verification_prompt(goal="g", step={}, target_file="a", original_content=old,
                                         new_content=new, syntax_issues=[])[1]["content"]
    assert "New content: b" in view("a", "b")
    long = "same\n" * 5_000
    assert "+changed at the end" in view(long, long + "changed at the end\n")


def test_github_read_tools_accept_owner_slash_repo(tmp_path, monkeypatch) -> None:
    runner, _ = _runner(tmp_path)
    seen: list[tuple] = []

    async def record(*args: Any) -> str:
        seen.append(args)
        return "ok"

    monkeypatch.setattr(runner.github, "list_branches", record)
    monkeypatch.setattr(runner.github, "read_repo_file", record)
    asyncio.run(runner._dispatch_tool("github_list_branches", {"repo_name": "o/r"}))
    asyncio.run(runner._dispatch_tool("github_read_repo_file", {"repo_name": "o/r", "path": "a"}))
    assert seen == [("o", "r"), ("o", "r", "a", "main")]


# ── review round: an edit lands on the right lines or not at all ─────────────

def _edit(original: str, old: str, new: str) -> tuple[str | None, str]:
    _, content, issue = step_files.apply_edit_reply(EDIT.format(path="a", old=old, new=new), original)
    return content, issue


@pytest.mark.parametrize("original,old,new,expected", [
    ("a network of two parts\nb\ntwo", "two", "2", "a network of two parts\nb\n2"),
    ("support = 8080\nport = 80\n", "port = 80 ", "port = 81", "support = 8080\nport = 81\n"),
    ("support = 8080\r\nport = 80\r\n", "port = 80", "port = 81\nx = 1", "support = 8080\r\nport = 81\r\nx = 1\r\n"),
    ("a\r\nb", "b", "c", "a\r\nc"),
    ("a\nb\nc\n", "b", "", "a\n\nc\n"),
])
def test_an_edit_changes_whole_lines_and_keeps_line_endings(original, old, new, expected) -> None:
    assert _edit(original, old, new) == (expected, "")


def test_equal_lines_are_ambiguous_with_windows_line_endings_too() -> None:
    content, issue = _edit("a = 1\r\nb\r\na = 1\r\n", "a = 1", "a = 2")
    assert content is None and "more than once" in issue


@pytest.mark.parametrize("reply", [
    EDIT.format(path="a", old="Changes\n=======\nold", new="new"),
    EDIT.format(path="a", old="old", new="new") + "\n<<<<<<< SEARCH\nend\n=======\nfi",
    "FILE: a\nACTION: edit\n<<<<<<< SEARCH\nold\n=======\nnew\n<<<<<<< SEARCH\nend\n=======\nfin\n>>>>>>> REPLACE",
    EDIT.format(path="a", old="old", new="new") + "\n>>>>>>> REPLACE",
])
def test_markers_that_do_not_pair_up_refuse_the_whole_reply(reply: str) -> None:
    _, content, issue = step_files.apply_edit_reply(reply, "Changes\n=======\nold\nend\n")
    assert content is None and "do not pair up" in issue


def test_a_badly_formatted_edit_is_asked_for_again_not_turned_into_a_whole_file(tmp_path, monkeypatch) -> None:
    runner, root = _runner(tmp_path)
    good = EDIT.format(path="notes.txt", old="two", new="2")
    model = Model(monkeypatch, [good.replace("FILE:", "**FILE:**").replace("ACTION: edit", "**ACTION:** edit"), good])
    assert _step(runner, ["notes.txt"])["status"] == "applied"
    assert (root / "notes.txt").read_text() == "one\n2\n"
    assert "not in the required format" in model.prompts[1]


def test_a_reply_cannot_cut_another_long_file(tmp_path, monkeypatch) -> None:
    body = "line of text\n" * 4_000
    runner, root = _runner(tmp_path, **{"big.md": body})
    Model(monkeypatch, ["FILE: big.md\nACTION: replace\n```text\nshort\n```"] * 5)
    assert _step(runner, ["notes.txt"])["status"] == "failed"
    assert (root / "big.md").read_text() == body


def test_a_step_without_a_file_is_not_done_by_an_unrelated_edit(tmp_path, monkeypatch) -> None:
    runner, root = _runner(tmp_path, **{"b.txt": "b\n"})
    edit = {"tool": "edit_file", "args": {"path": "b.txt", "old_string": "b", "new_string": "c"}}
    model = Model(monkeypatch, [EDIT.format(path="notes.txt", old="two", new="2")], files=["notes.txt"], tools=[edit])
    result = _step(runner, ["<module>"])
    assert model.asked == 1 and sorted(result["changed_files"]) == ["b.txt", "notes.txt"]

    (root / "b.txt").write_text("b\n")
    Model(monkeypatch, files=[], tools=[edit])
    assert _step(runner, ["<module>"])["status"] == "skipped"


def test_a_tool_edit_that_changes_nothing_is_not_the_steps_change(tmp_path, monkeypatch) -> None:
    runner, root = _runner(tmp_path)
    Model(monkeypatch, [EDIT.format(path="notes.txt", old="two", new="2")],
          tools=[{"tool": "edit_file", "args": {"path": "notes.txt", "old_string": "two", "new_string": "two"}}])
    assert _step(runner, ["notes.txt"])["status"] == "applied"
    assert (root / "notes.txt").read_text() == "one\n2\n"


def test_a_file_the_sandbox_cannot_read_is_left_alone(tmp_path, monkeypatch) -> None:
    runner, _ = _runner(tmp_path)

    class Broken:
        async def call_tool(self, name: str, _args: dict[str, Any]) -> str:
            assert name == "read_file"
            raise OSError("connection lost")

    runner._mcp = Broken()
    model = Model(monkeypatch)
    result = _step(runner, ["notes.txt"])
    assert result["status"] == "failed" and "could not be read" in result["issues"][0] and model.prompts == []


def test_the_shown_file_keeps_its_leading_indentation() -> None:
    from agent.prompts import build_execution_prompt

    prompt = build_execution_prompt(goal="g", step={}, target_file="a", context_items=[], feedback_issues=[],
                                    current_content="\n    indented\n")
    assert "target file:\n\n    indented\n" in prompt[1]["content"]


def test_a_change_the_verifier_cannot_see_whole_is_refused() -> None:
    old, new = "a" * 12_000 + "\n", "b" * 12_000 + "\n"
    assert "+" + "b" * 12_000 in step_files.verifier_view(old, new)
    assert step_files.unchecked_change(old, new) == []
    assert step_files.unchecked_change("a\n" * 30_000, "b\n" * 30_000)


def test_a_shortened_sandbox_read_is_never_edited(tmp_path, monkeypatch) -> None:
    runner, _ = _runner(tmp_path)

    class Short:
        async def call_tool(self, name: str, _args: dict[str, Any]) -> str:
            assert name == "read_file"
            return "one\ntwo\n…[truncated 9 chars]"

    runner._mcp = Short()
    model = Model(monkeypatch)
    result = _step(runner, ["notes.txt"])
    assert result["status"] == "failed" and "read whole" in result["issues"][0] and model.prompts == []


def test_an_unformatted_reply_for_a_long_file_asks_for_an_edit(tmp_path, monkeypatch) -> None:
    runner, _ = _runner(tmp_path, **{"big.md": "line\n" * 6_000 + "end\n"})
    model = Model(monkeypatch, ["I changed it.", EDIT.format(path="big.md", old="end", new="fin")])
    assert _step(runner, ["big.md"])["status"] == "applied"
    assert "too long to return whole" in model.prompts[1]


def test_delivery_accepts_a_file_a_step_found_for_itself(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    import agent.pr_gate as pr_gate

    seen: dict[str, Any] = {}
    monkeypatch.setattr(pr_gate, "run_pr_gate", lambda *_a, **kw: seen.update(kw) or pr_gate.GateReport())
    runner, _ = _runner(tmp_path)
    plan = SimpleNamespace(goal="g", steps=[SimpleNamespace(files=["<module>"])])
    done = [{"status": "applied", "changed_files": ["notes.txt"], "resolved_files": ["notes.txt"]}]
    assert asyncio.run(runner._pr_blockers(done, plan)) == []
    assert seen["planned_files"] == ["<module>", "notes.txt"]


def test_a_new_file_nobody_named_is_asked_for_not_written_to_a_made_up_path(tmp_path, monkeypatch) -> None:
    runner, root = _runner(tmp_path)
    reply = "FILE: docs/new.md\nACTION: create\n```text\nhello\n```"
    Model(monkeypatch, [reply], files=["docs/new.md"])
    step = {"id": 5, "description": "write the guide", "files": [], "type": "create"}
    result = asyncio.run(runner._execute_step(goal="g", step=step, requested_model=None))
    assert result["changed_files"] == ["docs/new.md"] and step["resolved_files"] == ["docs/new.md"]

    Model(monkeypatch, files=[])
    assert _step(runner, [], "create")["status"] == "skipped"
    assert not (root / "generated").exists()


@pytest.mark.parametrize("sandboxed", [False, True])
@pytest.mark.parametrize("exists", [False, True])
def test_an_empty_write_counts_only_when_it_creates_the_file(tmp_path, monkeypatch, sandboxed, exists) -> None:
    from agent.write_gate import gated_write

    runner, root = _runner(tmp_path, **({"pkg.py": ""} if exists else {}))
    Model(monkeypatch)

    class Sandbox:
        async def call_tool(self, name: str, args: dict[str, Any]) -> str:
            if name == "read_file":
                return (root / args["path"]).read_text()
            (root / args["path"]).write_text(args["content"])
            return "ok"

    if sandboxed:
        runner._mcp = Sandbox()
    outcome = asyncio.run(gated_write(
        runner, "write_file", {"path": "pkg.py", "content": ""}, goal="g", step={"id": 1},
        verifier_model="m", user_id=None, memory_store=None))
    assert outcome.applied_path == (None if exists else "pkg.py")
    assert (root / "pkg.py").exists()


@pytest.mark.parametrize("name,body", [("big.md", "line of text\n" * 4_000), ("b.txt", "b1\nb2\n")], ids=["long", "short"])
def test_a_stray_file_line_cannot_erase_another_file(tmp_path, monkeypatch, name, body) -> None:
    runner, root = _runner(tmp_path, **{name: body})
    reply = f"FILE: notes.txt is fine as it is.\nFILE: {name}\nACTION: append\n```text\nlast\n```"
    Model(monkeypatch, [reply] * 5)
    _step(runner, ["notes.txt"])
    written = (root / name).read_text()
    assert written.startswith(body) and written.endswith("last\n")
    assert (root / "notes.txt").read_text() == "one\ntwo\n"

    (root / name).write_text(body)
    Model(monkeypatch, [f"FILE: notes.txt\nACTION: keep\n{reply}"] * 9)
    assert _step(runner, ["notes.txt"])["status"] == "failed"
    assert (root / name).read_text() == body


def test_edits_for_two_files_in_one_reply_are_refused(tmp_path, monkeypatch) -> None:
    runner, root = _runner(tmp_path, **{"b.txt": "two\n"})
    both = EDIT.format(path="notes.txt", old="one", new="1") + "\n" + EDIT.format(path="b.txt", old="two", new="B2")
    model = Model(monkeypatch, [both] * 5)
    assert _step(runner, ["notes.txt"])["status"] == "failed"
    assert "more than one file" in model.prompts[1]
    assert (root / "notes.txt").read_text() == "one\ntwo\n" and (root / "b.txt").read_text() == "two\n"


def test_a_change_too_large_to_review_is_refused_in_a_step_and_in_the_gate(tmp_path, monkeypatch) -> None:
    from agent.write_gate import gated_write

    runner, root = _runner(tmp_path)
    body = "\n".join(f"line {i}" for i in range(6_000))
    Model(monkeypatch, [f"FILE: notes.txt\nACTION: replace\n```text\n{body}\n```"] * 6)
    result = _step(runner, ["notes.txt"])
    assert result["status"] == "failed" and "too large to review" in str(result["issues"])
    outcome = asyncio.run(gated_write(
        runner, "write_file", {"path": "notes.txt", "content": body}, goal="g", step={"id": 1},
        verifier_model="m", user_id=None, memory_store=None))
    assert outcome.applied_path is None and "too large to review" in str(outcome.result)
    assert (root / "notes.txt").read_text() == "one\ntwo\n"


def test_the_reward_model_never_replaces_the_verifier_on_text_it_sees_in_part(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    import agent.loop as loop_mod

    scored: list[str] = []

    async def score(prompt: str, response: str) -> Any:
        scored.append(response)
        return SimpleNamespace(score=1.0, model_used="reward")

    runner, _ = _runner(tmp_path)
    monkeypatch.setattr(loop_mod, "_REWARD_ENABLED", True)
    monkeypatch.setattr(runner, "_get_reward_scorer", lambda: SimpleNamespace(is_available=True, score=score))
    long = "\n".join(f"line {i}" for i in range(1_000))
    Model(monkeypatch, [f"FILE: notes.txt\nACTION: replace\n```text\n{long}\n```"] * 6,
          verdict={"status": "fail", "issues": ["wrong"]})
    assert _step(runner, ["notes.txt"])["status"] == "failed" and scored == []


def test_a_run_records_the_files_a_step_found_even_when_a_tool_changed_them(tmp_path, monkeypatch) -> None:
    from agent.models import AgentPlan

    runner, _ = _runner(tmp_path)
    plan = AgentPlan.model_validate({"goal": "g", "steps": [
        {"id": 1, "description": "fix it", "files": ["<module>"], "type": "edit"}]})

    async def fake_plan(*_a: Any, **_k: Any) -> AgentPlan:
        return plan

    monkeypatch.setattr(runner, "_generate_plan", fake_plan)
    Model(monkeypatch, ['{"verdict":"APPROVED"}'] * 9, files=["notes.txt"],
          tools=[{"tool": "edit_file", "args": {"path": "notes.txt", "old_string": "two", "new_string": "2"}}])
    result = asyncio.run(runner.run(instruction="go", history=[], requested_model=None, auto_commit=False, max_steps=3))
    step = result["steps"][0]
    assert step["status"] == "applied" and step["changed_files"] == ["notes.txt"]
    assert step["resolved_files"] == ["notes.txt"]


@pytest.mark.parametrize("label", ["**FILE:** b.txt\n**ACTION:** edit", "FILE: b.txt\nACTION: Edit", "File: b.txt", "### b.txt"])
def test_a_second_file_named_in_any_style_refuses_the_reply(label: str) -> None:
    block = EDIT.format(path="a", old="two", new="B2").split("ACTION: edit\n")[1]
    reply = EDIT.format(path="a", old="one", new="1") + f"\n{label}\n{block}"
    _, content, issue = step_files.apply_edit_reply(reply, "one\ntwo\n")
    assert content is None and "more than one file" in issue
    _, content, issue = step_files.apply_edit_reply(reply.replace(label, "And the second place:"), "one\ntwo\n")
    assert (content, issue) == ("1\nB2\n", "")


@pytest.mark.parametrize("label", [
    "FILE: src/a.py\nACTION: edit", "**File:** `src/a.py`", "### src/a.py", "# Change the second line",
])
def test_repeating_the_same_file_before_each_edit_is_fine(label: str) -> None:
    block = EDIT.format(path="src/a.py", old="two", new="B2").split("ACTION: edit\n")[1]
    first = EDIT.format(path="src/a.py", old="one", new="1")
    assert step_files.apply_edit_reply(f"{first}\n{label}\n{block}", "one\ntwo\n") == ("src/a.py", "1\nB2\n", "")
    for other in ("FILE: src/b.py\nACTION: edit", "### b.py", "## src/b", "FILE:"):
        assert step_files.apply_edit_reply(f"{first}\n{other}\n{block}", "one\ntwo\n")[1] is None
