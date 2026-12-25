"""A plan step can see, name and rewrite the project's files (agent/step_files.py).

Production 2026-12-23: steps failed although the model's edit was right. The write prompt
never held the file, a whole-file answer was the only accepted one, ``/app/x.py`` was refused
without a retry, plans used names like ``tests/test_<module>.py``, and the Verifier read only
the first 10,000 characters of the new file and never the change.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from agent import step_files as sf
from agent.loop import AgentRunner
from agent.mcp_client import MCPFileNotFoundError, MCPUnavailableError
from agent.models import AgentPlan
from agent.prompts import build_planning_prompt, build_verification_prompt

BIG = "\n".join(f"def func_{i}():\n    return {i}\n" for i in range(4000)) + "\n"
EDIT = "FILE: {p}\nACTION: edit\n<<<<<<< SEARCH\n{a}\n=======\n{b}\n>>>>>>> REPLACE"


class Script:
    """Fixed model answers for one step, and every prompt it was sent."""

    def __init__(self, writes: list[str], files: Any = None, tools: list[dict] | None = None):
        self.writes, self.files, self.tools = iter(writes), files, iter(tools or [])
        self.prompts: dict[str, list[str]] = {"write": [], "verify": [], "choose": [], "reformat": []}

    async def text(self, model: str, messages: list[dict[str, str]], role: str | None = None) -> str:
        kind = "write" if "executing ONE step" in messages[0]["content"] else "reformat"
        self.prompts[kind].append(messages[1]["content"])
        return next(self.writes)

    async def json(self, model: str, messages: list[dict[str, str]], role: str | None = None) -> Any:
        system = messages[0]["content"]
        if system.startswith("Check syntax and logic"):
            self.prompts["verify"].append(messages[1]["content"])
            return {"status": "pass", "issues": []}
        if system.startswith("Choose the project file"):
            self.prompts["choose"].append(messages[1]["content"])
            return {"files": self.files}
        return next(self.tools, {"tool": "finish", "args": {"reason": "ok"}})


def _step(root: Path, script: Script, files: list[str], mcp: Any = None, **extra: Any) -> dict[str, Any]:
    runner = AgentRunner(ollama_base="http://localhost:11434", workspace_root=root)
    runner._chat_text, runner._chat_json = script.text, script.json  # type: ignore[method-assign]
    runner._empirical_verify_async = _no_checks  # type: ignore[method-assign]
    runner._mcp = mcp
    step = {"id": 1, "description": "change it", "files": files, "type": "edit", **extra}
    return asyncio.run(runner._execute_step(goal="g", step=step, requested_model=None))


async def _no_checks(changed: list[str]) -> list[str]:
    return []


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "app.py").write_text("import os\n\nx = 1\ny = 2\n", encoding="utf-8")
    (tmp_path / "big.py").write_text(BIG, encoding="utf-8")
    return tmp_path


# ── 1 and 2: the model sees the file and may answer with a small edit ──────────

def test_the_write_prompt_holds_the_current_file_and_an_edit_changes_only_its_lines(repo):
    script = Script([EDIT.format(p="app.py", a="x = 1", b="x = 5")])
    result = _step(repo, script, ["app.py"])
    assert result["status"] == "applied", result
    assert "import os\n\nx = 1\ny = 2" in script.prompts["write"][0]
    assert (repo / "app.py").read_text() == "import os\n\nx = 5\ny = 2\n"


def test_a_large_file_is_shown_in_part_and_can_be_edited_but_not_replaced(repo):
    script = Script(["FILE: big.py\nACTION: replace\n```python\nx = 1\n```",
                     EDIT.format(p="big.py", a="    return 3210", b="    return -1")])
    result = _step(repo, script, ["big.py"], description="fix func_3210 in big.py")
    assert result["status"] == "applied", result
    first, second = script.prompts["write"]
    assert "def func_3210()" in first and "lines not shown" in first and len(first) < 70_000
    assert "too large to replace" in second
    assert (repo / "big.py").read_text() == BIG.replace("    return 3210\n", "    return -1\n")


def test_append_keeps_everything_in_a_file_over_the_old_read_limit(tmp_path):
    text = "line of history\n" * 20_000  # 320,000 characters; the old read stopped at 200,000
    (tmp_path / "CHANGES.txt").write_text(text, encoding="utf-8")
    result = _step(tmp_path, Script(["FILE: CHANGES.txt\nACTION: append\n```text\nnew entry\n```"]), ["CHANGES.txt"])
    assert result["status"] == "applied", result
    assert (tmp_path / "CHANGES.txt").read_text() == text + "\nnew entry\n"


def test_an_edit_that_does_not_match_once_is_explained_and_retried(repo):
    (repo / "app.py").write_text("a = 1\nb = 0\na = 1\n", encoding="utf-8")
    script = Script([EDIT.format(p="app.py", a="nope", b="z"), EDIT.format(p="app.py", a="a = 1", b="z"),
                     EDIT.format(p="app.py", a="b = 0\na = 1", b="b = 0\na = 2")])
    result = _step(repo, script, ["app.py"])
    assert result["status"] == "applied", result
    assert "matches 0 places" in script.prompts["write"][1] and "matches 2 places" in script.prompts["write"][2]
    assert (repo / "app.py").read_text() == "a = 1\nb = 0\na = 2\n"


@pytest.mark.parametrize("head", ["**FILE:** `app.py`\n**ACTION:** edit", "### FILE: app.py\n### ACTION: edit",
                                  "**FILE: app.py**\n**ACTION: edit**"])
def test_decorated_headers_are_read_without_a_second_request(repo, head):
    script = Script([EDIT.format(p="app.py", a="x = 1", b="x = 5").replace("FILE: app.py\nACTION: edit", head)])
    result = _step(repo, script, ["app.py"])
    assert result["status"] == "applied" and result["changed_files"] == ["app.py"], result
    assert script.prompts["reformat"] == [] and (repo / "app.py").read_text() == "import os\n\nx = 5\ny = 2\n"


def test_an_edit_is_never_reshaped_into_a_whole_file(repo):
    edit = "Here is the change:\n<<<<<<< SEARCH\nx = 1\n=======\nx = 5\n>>>>>>> REPLACE"
    script = Script([edit, "FILE: app.py\nACTION: replace\n```\nx = 5\n```"] * 3)
    assert _step(repo, script, ["app.py"])["status"] == "failed"
    assert (repo / "app.py").read_text() == "import os\n\nx = 1\ny = 2\n"


BLOCK = EDIT.split("edit\n")[1]


@pytest.mark.parametrize("second", ["FILE: b.txt\nACTION: edit", "**FILE:** b.txt\n**ACTION:** edit", "### b.txt",
                                    "**b.txt**", "`b.txt`:", "b.txt", "### File: b.txt", "**File: b.txt**", "### 2. b.txt"])
def test_an_edit_for_a_second_file_is_never_misplaced_or_dropped_unsaid(repo, second):
    (repo / "b.txt").write_text("y = 2\n", encoding="utf-8")
    both = EDIT.format(p="app.py", a="x = 1", b="x = 5") + f"\n\n{second}\n" + BLOCK.format(a="y = 2", b="y = 7")
    script = Script([both, EDIT.format(p="app.py", a="x = 1", b="x = 5")])
    assert _step(repo, script, ["app.py"])["status"] == "applied"
    assert "also changes b.txt" in script.prompts["write"][1]
    assert (repo / "app.py").read_text() == "import os\n\nx = 5\ny = 2\n" and (repo / "b.txt").read_text() == "y = 2\n"


def test_a_second_file_with_its_own_turn_costs_no_retry(repo):
    (repo / "b.txt").write_text("y = 2\n", encoding="utf-8")
    second = EDIT.format(p="b.txt", a="y = 2", b="y = 7")
    script = Script([EDIT.format(p="app.py", a="x = 1", b="x = 5") + "\n" + second, second])
    result = _step(repo, script, ["app.py", "b.txt"])
    assert result["changed_files"] == ["app.py", "b.txt"] and len(script.prompts["write"]) == 2, result
    assert (repo / "b.txt").read_text() == "y = 7\n"


@pytest.mark.parametrize("between", ["FILE: app.py\nACTION: edit", "**FILE:** app.py\n**ACTION:** edit", "### app.py",
                                     "### `app.py`:", "### 1.2", "### os.path", "> FILE: note", "Then the other:"])
def test_every_edit_of_the_same_file_is_applied(repo, between):
    raw = (f"FILE: app.py\nACTION: edit\n{between}\n" + BLOCK.format(a="x = 1", b="x = 5") + f"\n{between}\n"
           + BLOCK.format(a="y = 2", b="y = 7"))
    assert _step(repo, Script([raw]), ["app.py"])["status"] == "applied"
    assert (repo / "app.py").read_text() == "import os\n\nx = 5\ny = 7\n"


@pytest.mark.parametrize("line,path", [
    ("FILE:__init__.py", "__init__.py"), ("**FILE:** pkg/__init__.py", "pkg/__init__.py"), ("__FILE:__ new.py", "new.py"),
    ("**FILE**: a.py", "a.py"), ("**FILE: `a.py`**", "a.py"), ("FILE: **a.py**", "a.py"), ("FILE: _private_", "_private_"),
    ("FILE: app/[id]/my page.tsx", "app/[id]/my page.tsx"), ("FILE: *.py", "*.py"), ("### File: .github/x.yml", ".github/x.yml")])
def test_file_names_are_read_exactly(line, path):
    assert sf.parse_answer(f"{line}\n**ACTION:** `none`", "x").path == path
    assert sf.parse_answer(f"{line} ACTION: none", "x").path == path


def test_a_reply_of_spaces_or_labels_is_read_quickly():
    import time

    start = time.perf_counter()
    for raw in ("FILE:" + " " * 50_000, "FILE:" + "\n" * 20_000, "FILE: a\n" * 5_000, "**" * 30_000, "FILE: a" + "_" * 50_000):
        assert sf.parse_answer(raw, "x") is None
    assert time.perf_counter() - start < 2


@pytest.mark.parametrize("mark", ["<<<<<<<SEARCH", "<<<<<<< ORIGINAL", "<<<<<<< search", "<<<<<< SEARCH"])
def test_other_marker_spellings_are_not_reshaped_into_a_whole_file(repo, mark):
    raw = EDIT.format(p="app.py", a="x = 1", b="x = 5").replace("<<<<<<< SEARCH", mark)
    whole = "FILE: app.py\nACTION: replace\n```\nx = 5\n```"
    assert _step(repo, Script([raw, whole] * 3), ["app.py"])["status"] == "failed"
    assert (repo / "app.py").read_text() == "import os\n\nx = 1\ny = 2\n"


def test_an_answer_that_changes_nothing_is_not_a_change(repo):
    same = EDIT.format(p="app.py", a="x = 1", b="x = 1")
    script = Script([same, "FILE: app.py\nACTION: replace\n```\nimport os\n\nx = 1\ny = 2\n```", same])
    result = _step(repo, script, ["app.py"])
    assert result["status"] == "failed" and result["changed_files"] == [] and "changes nothing" in result["issues"][0]


def test_a_run_hands_each_step_what_the_earlier_ones_found(repo):
    """Through the real run loop: nothing here sets the runner's attributes by hand."""
    runner = AgentRunner(ollama_base="http://localhost:11434", workspace_root=repo)
    script = Script([EDIT.format(p="app.py", a="x = 1", b="x = 5"), '{"verdict":"APPROVED"}', "ok", "ok"],
                    tools=[{"tool": "read_file", "args": {"path": "note.txt"}}])
    (repo / "note.txt").write_text("the magic number is 42\n", encoding="utf-8")
    runner._chat_text, runner._chat_json = script.text, script.json
    runner._empirical_verify_async = _no_checks

    async def fake_plan(*_a, **_k):
        return AgentPlan.model_validate({"goal": "g", "steps": [
            {"id": 1, "description": "look", "files": ["note.txt"], "type": "analyze"},
            {"id": 2, "description": "fix", "files": ["app.py"], "type": "edit"}]})

    runner._generate_plan = fake_plan
    asyncio.run(runner.run(instruction="go", history=[], requested_model=None, auto_commit=False, max_steps=3))
    assert "the magic number is 42" in script.prompts["write"][0]


def test_an_absolute_workspace_path_is_the_same_file(repo):
    assert sf.project_path(repo, f"{repo.as_posix()}/src/a.py") == "src/a.py"
    other = f"{repo.as_posix()}-other/a.py"
    assert sf.project_path(repo, other) == other


def test_a_cut_off_answer_is_never_closed_by_the_reformatting_pass(repo):
    cut = "FILE: app.py\nACTION: replace\n```python\nimport os\n"
    script = Script([cut, cut, cut])
    result = _step(repo, script, ["app.py"])
    assert result["status"] == "failed" and "TRUNCATED" in result["issues"][0]
    assert script.prompts["reformat"] == []
    assert (repo / "app.py").read_text() == "import os\n\nx = 1\ny = 2\n"


def test_replacing_another_existing_file_needs_a_look_at_it_first(repo):
    whole = "FILE: app.py\nACTION: replace\n```python\nx = 9\n```"
    script = Script([whole, EDIT.format(p="app.py", a="x = 1", b="x = 9")])
    result = _step(repo, script, ["new.py"])
    assert result["status"] == "applied" and result["changed_files"] == ["app.py"], result
    assert "x = 1\ny = 2" in script.prompts["write"][1]
    assert (repo / "app.py").read_text() == "import os\n\nx = 9\ny = 2\n"


def test_a_file_the_tool_loop_already_fixed_needs_no_second_edit(repo):
    call = {"tool": "edit_file", "args": {"path": "app.py", "old_string": "x = 1", "new_string": "x = 8"}}
    script = Script(["FILE: app.py\nACTION: none"], tools=[call])
    result = _step(repo, script, ["app.py"])
    assert result["status"] == "applied" and result["changed_files"] == ["app.py"], result
    assert "ACTION: none" in script.prompts["write"][0]


def test_no_change_is_not_accepted_for_an_untouched_file(repo):
    script = Script(["FILE: app.py\nACTION: none"] * 3)
    result = _step(repo, script, ["app.py"])
    assert result["status"] == "failed" and "still needs this step's edit" in result["issues"][0]
    assert "ACTION: none" not in script.prompts["write"][0]


def test_no_change_for_another_file_does_not_finish_the_step(repo):
    """The review's case: an earlier step changed app.py, this one must change new.py."""
    script = Script(["FILE: app.py\nACTION: none"] * 3)
    runner = AgentRunner(ollama_base="http://localhost:11434", workspace_root=repo)
    runner._chat_text, runner._chat_json = script.text, script.json  # type: ignore[method-assign]
    runner._applied_content = {"app.py": "x = 1\n"}
    step = {"id": 2, "description": "d", "files": ["big.py"], "type": "edit"}
    result = asyncio.run(runner._execute_step(goal="g", step=step, requested_model=None))
    assert result["status"] == "failed" and result["changed_files"] == []


@pytest.mark.parametrize("path", ["f.js", "f.yaml", "f.py"])
def test_a_second_code_block_after_the_file_is_not_part_of_it(repo, path):
    raw = f"FILE: {path}\nACTION: replace\n```js\na = 1\n```\n\nUsage:\n```js\nrun(a)\n```"
    assert _step(repo, Script([raw]), [path])["status"] == "applied"
    assert (repo / path).read_text() == "a = 1\n"


def test_an_empty_answer_never_blanks_a_file_but_can_create_one(repo):
    raw = "FILE: {}\nACTION: {}\n```python\n```"
    result = _step(repo, Script([raw.format("app.py", "replace")] * 3), ["app.py"])
    assert result["status"] == "failed" and "x = 1" in (repo / "app.py").read_text()
    assert _step(repo, Script([raw.format("pkg/__init__.py", "create")]), ["pkg/__init__.py"])["status"] == "applied"


def test_append_keeps_the_blank_lines_that_separate_it(repo):
    raw = "FILE: app.py\nACTION: append\n```python\n\n\ndef b():\n    pass\n```"
    assert _step(repo, Script([raw]), ["app.py"])["status"] == "applied"
    assert (repo / "app.py").read_text() == "import os\n\nx = 1\ny = 2\n\n\n\ndef b():\n    pass\n"


def test_an_addition_is_set_apart_and_an_empty_one_is_refused(repo):
    raw = "FILE: notes.md\nACTION: append\n```md\n{}\n```"
    (repo / "notes.md").write_text("first.\n", encoding="utf-8")
    assert _step(repo, Script([raw.format("second.")]), ["notes.md"])["status"] == "applied"
    assert (repo / "notes.md").read_text() == "first.\n\nsecond.\n"
    assert _step(repo, Script([raw.format("")] * 3), ["notes.md"])["status"] == "failed"


@pytest.mark.parametrize("rest", [
    "\n```\n\nUsage:\n```bash\nrun\n```", "\n```\n\nOutput:\n```\nok\n```", "\n\n```\nls\n```",
    "\n```\n\nAnd the other:\nFILE: g.md\nACTION: replace\n```md\n# G\n```", "\n```\nDone.",
])
def test_markdown_whose_end_is_unclear_is_asked_for_again(repo, rest):
    (repo / "f.md").write_text("old\n", encoding="utf-8")
    good = "FILE: f.md\nACTION: replace\n````md\n# T\n````"
    bad = "FILE: f.md\nACTION: replace\n```md\n# T\n\nbody" + rest
    script = Script([bad, "no idea", good])  # the reformatting pass does not help either
    assert _step(repo, script, ["f.md"])["status"] == "applied"
    assert "````" in script.prompts["write"][1]
    assert (repo / "f.md").read_text() == "# T\n"


def test_markdown_with_plain_code_blocks_is_written_whole(repo):
    fence = "````"
    doc = "# T\n\n```\nls\n```\n\nmore\n\n```bash\ncd\n```"
    raw = f"FILE: a.md\nACTION: create\n{fence}md\n{doc}\n{fence}"
    assert _step(repo, Script([raw]), ["a.md"])["status"] == "applied"
    assert (repo / "a.md").read_text() == doc + "\n"


def test_a_lost_sandbox_keeps_this_runs_edits_under_any_spelling(repo):
    class Gone:
        async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
            raise MCPUnavailableError("sandbox lost")

    runner = AgentRunner(ollama_base="http://localhost:11434", workspace_root=repo)
    runner._mcp, runner._applied_content = Gone(), {"app.py": "x = 'step one'\n"}
    assert asyncio.run(sf.load_view(runner, "./app.py", {})).text == "x = 'step one'\n"


class _Sandbox:
    """A sandbox whose copy differs from the host's."""

    def __init__(self, files: dict[str, str]):
        self.files = files

    async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
        if name == "read_file":
            if args["path"] not in self.files:
                raise MCPFileNotFoundError(args["path"])
            return self.files[args["path"]]
        if name == "apply_diff":
            self.files[args["path"]] = args["new_content"]
            return "ok"
        raise MCPUnavailableError(name)


def test_the_file_shown_and_edited_is_the_sandbox_copy(repo):
    box = _Sandbox({"app.py": "x = 'sandbox'\n"})
    script = Script([EDIT.format(p="app.py", a="x = 'sandbox'", b="x = 3")])
    assert _step(repo, script, ["app.py"], mcp=box)["status"] == "applied"
    assert box.files["app.py"] == "x = 3\n"
    assert "import os" not in script.prompts["write"][0]


def test_an_unreadable_file_is_not_rewritten_blind(tmp_path):
    (tmp_path / "logo.txt").write_bytes(b"\xff\xfe\x00bad")
    script = Script([])
    result = _step(tmp_path, script, ["logo.txt"])
    assert result["status"] == "failed" and "could not be read" in result["issues"][0]
    assert script.prompts["write"] == []


@pytest.mark.parametrize("raw", [
    "no format at all",
    "FILE: a.py\nACTION: edit\n<<<<<<< SEARCH\na\n=======\nb\n",  # never closed
    "FILE: a.py\nACTION: edit\n<<<<<<< SEARCH\na\n=======\nb\n=======\nc\n>>>>>>> REPLACE",  # which divider?
    "FILE: a.md\nACTION: replace\n```md\n# T\n```bash\nls\n```\ncut off he",  # inner fence, not the end
])
def test_malformed_answers_are_not_guessed_at(raw):
    assert sf.parse_answer(raw, "a.py") is None


def test_answers_keep_inner_fences_and_can_delete_or_blank_lines():
    doc = sf.parse_answer("FILE: a.md\nACTION: create\n```md\n# T\n```bash\nls\n```\nend\n```", "x")
    assert doc is not None and doc.content == "# T\n```bash\nls\n```\nend"
    view = sf.FileView("a.py", "a\nb  \r\nc\n", "")
    for block, want in (("b\n=======", "a\nc\n"), ("b\n=======\n", "a\n\r\nc\n"), ("b\n=======\nB\nD", "a\nB\r\nD\r\nc\n")):
        answer = sf.parse_answer(f"FILE: a.py\nACTION: edit\n<<<<<<< SEARCH\n{block}\n>>>>>>> REPLACE", "x")
        assert answer is not None and sf.apply_answer(answer, view, str) == (want, "")


# ── 3: container paths name project files, and nothing else gets through ───────

def test_a_container_path_reaches_the_project_file(repo):
    script = Script([EDIT.format(p="/app/app.py", a="x = 1", b="x = 7")],
                    tools=[{"tool": "read_file", "args": {"path": "/app/app.py"}}])
    result = _step(repo, script, ["/home/user/repo/app.py"])
    assert result["status"] == "applied" and result["changed_files"] == ["app.py"], result
    assert "import os" in str(result["observations"][0]["result"])


def test_tool_loop_edits_accept_container_paths(repo):
    call = {"tool": "edit_file", "args": {"path": "/app/app.py", "old_string": "x = 1", "new_string": "x = 8"}}
    result = _step(repo, Script([], tools=[call]), [], type="analyze")
    assert result["changed_files"] == ["app.py"] and "x = 8" in (repo / "app.py").read_text()


@pytest.mark.parametrize("path", ["/app/../etc/passwd", "/etc/passwd", "/application/x.py", "../app.py", "/app/.env"])
def test_the_boundary_check_still_refuses(repo, path):
    (repo / ".env").write_text("KEY=1\n", encoding="utf-8")
    script = Script(["FILE: x\nACTION: replace\n```\nx\n```"])
    result = _step(repo, script, [path])
    assert result["status"] == "failed" and "Security" in result["issues"][0], result
    assert script.prompts["write"] == []


def test_one_file_has_one_spelling(repo):
    assert [sf.project_path(repo, p) for p in ("./app.py", "a/../app.py", "../x", "agent/", ".", "", "/etc/x")] == [
        "app.py", "app.py", "../x", "agent/", ".", "", "/etc/x"]


def test_a_workspace_that_really_is_under_app_keeps_its_own_paths(repo, monkeypatch):
    monkeypatch.setattr(sf, "_CONTAINER_ROOTS", (repo.parent.as_posix(),))
    assert sf.project_path(repo, (repo / "app.py").as_posix()) == "app.py"


# ── 4: made-up names never reach a file ────────────────────────────────────────

@pytest.mark.parametrize("name", ["tests/test_<module>.py", "<module identified in steps 2-3>", "src/*.py", "agent/",
                                  "tests/test_{name}.py", "path/to/file.py", "file chosen in step 4", "TBD", ""])
def test_placeholder_names(name):
    assert sf.is_placeholder(name)


@pytest.mark.parametrize("name", ["app/[slug]/page.tsx", "app/[...all]/page.tsx", "{{cookiecutter.slug}}/setup.py",
                                  "docs/My notes.md", ".github/workflows/ci.yml", "Dockerfile", "src/founding.py"])
def test_real_names_are_kept(name):
    assert not sf.is_placeholder(name)


def test_the_plan_loses_made_up_names_and_keeps_them_as_hints():
    plan = AgentPlan.model_validate({"goal": "g", "steps": [
        {"id": 1, "description": "look", "files": ["agent/"], "type": "analyze"},
        {"id": 2, "description": "fix", "files": ["agent/a.py", "tests/test_<module>.py"], "type": "edit"}]})
    look, fix = sf.reject_placeholders(plan).steps
    assert (look.files, look.file_hints) == (["agent/"], [])
    assert (fix.files, fix.file_hints) == (["agent/a.py"], ["tests/test_<module>.py"])
    assert "placeholder" in build_planning_prompt("x", [])[0]["content"]


def test_the_executor_picks_the_real_file(repo):
    script = Script([EDIT.format(p="app.py", a="x = 1", b="x = 6")], files=["app.py"])
    result = _step(repo, script, ["<module identified in steps 2-3>"])
    assert result["status"] == "applied" and result["changed_files"] == ["app.py"], result
    assert "identified in steps" in script.prompts["choose"][0]


def test_a_step_with_no_real_file_fails_without_writing_one(repo):
    result = _step(repo, Script([], files=["tests/test_<module>.py"]), ["tests/test_<module>.py"])
    assert result["status"] == "failed" and "No real file" in result["issues"][0]
    assert result["changed_files"] == [] and list(repo.rglob("test_*")) == []


# ── 5: the Verifier sees the change ────────────────────────────────────────────

def test_the_verifier_is_shown_a_change_deep_in_a_large_file(repo):
    script = Script([EDIT.format(p="big.py", a="    return 3999", b="    return -1")])
    assert _step(repo, script, ["big.py"])["status"] == "applied"
    seen = script.prompts["verify"][0]
    assert "-    return 3999" in seen and "+    return -1" in seen and len(seen) < 3000


def test_the_verifier_reads_a_new_file_whole():
    new = "a = 1\n" * 5000
    prompt = build_verification_prompt(goal="g", step={}, target_file="n.py", original_content="",
                                       new_content=new, syntax_issues=[])
    assert new in prompt[1]["content"]


# ── 5: steps build on each other, and only real changes count ──────────────────

def test_a_step_sees_what_earlier_steps_found(repo):
    seen: list[str] = []
    script = Script([EDIT.format(p="app.py", a="x = 1", b="x = 5")], files=["app.py"])
    runner = AgentRunner(ollama_base="http://localhost:11434", workspace_root=repo)

    async def json_reply(model, messages, role=None):
        if not messages[0]["content"].startswith(("Check", "Choose")):
            seen.append(messages[-1]["content"])
        return await script.json(model, messages, role)

    runner._chat_text, runner._chat_json = script.text, json_reply
    runner._empirical_verify_async = _no_checks
    runner._earlier_steps = [{"step_id": 1, "description": "find it", "status": "applied",
                              "observations": [{"tool": "search_code", "result": "the bug is in app.py:3"}]}]
    step = {"id": 2, "description": "fix it", "files": [], "file_hints": ["file found in step 1"], "type": "edit"}
    result = asyncio.run(runner._execute_step(goal="g", step=step, requested_model=None))
    assert result["status"] == "applied" and step["resolved_files"] == ["app.py"]
    for prompt in (seen[0], script.prompts["choose"][0], script.prompts["write"][0]):
        assert "the bug is in app.py:3" in prompt


def test_an_unrelated_tool_edit_does_not_finish_a_step_without_a_file(repo):
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    edit = {"tool": "edit_file", "args": {"path": "b.txt", "old_string": "b", "new_string": "c"}}
    script = Script([EDIT.format(p="app.py", a="x = 1", b="x = 5")], files=["app.py"], tools=[edit])
    result = _step(repo, script, ["<module>"])
    assert len(script.prompts["choose"]) == 1 and sorted(result["changed_files"]) == ["app.py", "b.txt"]
    assert _step(repo, Script([], files=[], tools=[{**edit, "args": {**edit["args"], "old_string": "c", "new_string": "b"}}]),
                 ["<module>"])["status"] == "failed"


@pytest.mark.parametrize("sandboxed", [False, True])
@pytest.mark.parametrize("before,after,counts", [("same\n", "same\n", False), ("", "", False), (None, "", True)])
def test_a_tool_write_counts_only_when_it_changes_something(tmp_path, sandboxed, before, after, counts):
    from agent.write_gate import gated_write

    if before is not None:
        (tmp_path / "a.txt").write_text(before, encoding="utf-8")
    script = Script([])
    runner = AgentRunner(ollama_base="http://localhost:11434", workspace_root=tmp_path)
    runner._chat_json = script.json

    class Sandbox:
        async def call_tool(self, name, args):
            if name == "read_file":
                return (tmp_path / args["path"]).read_text(encoding="utf-8")
            (tmp_path / args["path"]).write_text(args["content"], encoding="utf-8")
            return "ok"

    runner._mcp = Sandbox() if sandboxed else None
    outcome = asyncio.run(gated_write(runner, "write_file", {"path": "a.txt", "content": after}, goal="g",
                                      step={"id": 1}, verifier_model="m", user_id=None, memory_store=None))
    assert (outcome.applied_path == "a.txt") is counts


def test_a_sandbox_read_cut_by_its_cap_is_never_written_back(repo):
    class Short:
        async def call_tool(self, name, args):
            assert name == "read_file"
            return "x = 1\n…[truncated 9 chars]"

    script = Script([EDIT.format(p="app.py", a="x = 1", b="x = 5")])
    result = _step(repo, script, ["app.py"], mcp=Short())
    assert result["status"] == "failed" and "read whole" in result["issues"][0] and not script.prompts["write"]


def test_the_reward_model_never_passes_text_it_sees_in_part(repo, monkeypatch):
    from types import SimpleNamespace

    import agent.loop as loop_mod

    scored = []

    async def score(prompt, response):
        scored.append(response)
        return SimpleNamespace(score=1.0, model_used="reward")

    monkeypatch.setattr(loop_mod, "_REWARD_ENABLED", True)
    monkeypatch.setattr(AgentRunner, "_get_reward_scorer", lambda self: SimpleNamespace(is_available=True, score=score))
    assert _step(repo, Script([EDIT.format(p="big.py", a="    return 0", b="    return 1")]), ["big.py"])["status"] == "applied"
    assert scored == []
    assert _step(repo, Script([EDIT.format(p="app.py", a="x = 1", b="x = 5")]), ["app.py"])["status"] == "applied"
    assert len(scored) == 1


def test_a_run_delivers_a_file_the_executor_chose(repo, monkeypatch):
    import agent.pr_gate as pr_gate

    runner = AgentRunner(ollama_base="http://localhost:11434", workspace_root=repo)
    script = Script([EDIT.format(p="app.py", a="x = 1", b="x = 5"), '{"verdict":"APPROVED"}', "ok", "ok"], files=["app.py"])
    runner._chat_text, runner._chat_json = script.text, script.json
    runner._empirical_verify_async = _no_checks
    plan = AgentPlan.model_validate({"goal": "g", "steps": [
        {"id": 1, "description": "fix", "files": ["<module>"], "type": "edit"},
        {"id": 2, "description": "look", "files": ["big.py"], "type": "analyze"}]})

    async def fake_plan(*_a, **_k):
        return sf.reject_placeholders(plan)

    runner._generate_plan = fake_plan
    result = asyncio.run(runner.run(instruction="go", history=[], requested_model=None, auto_commit=False, max_steps=3))
    assert result["steps"][0]["resolved_files"] == ["app.py"]
    seen: dict[str, Any] = {}
    monkeypatch.setattr(pr_gate, "run_pr_gate", lambda *_a, **kw: seen.update(kw) or pr_gate.GateReport())
    assert asyncio.run(runner._pr_blockers(result["steps"], plan)) == []
    assert seen["planned_files"] == ["big.py"] and seen["chosen_files"] == ["app.py"]
    unrelated = [{"status": "failed", "resolved_files": ["a.py"], "changed_files": []},
                 {"status": "applied", "resolved_files": ["b.py"], "changed_files": ["a.py"]}]
    asyncio.run(runner._pr_blockers(unrelated, plan))
    assert seen["chosen_files"] == []


def test_a_chosen_file_is_in_scope_but_may_not_be_removed(tmp_path, monkeypatch):
    from agent import pr_gate

    monkeypatch.setattr(pr_gate, "_numstat", lambda ctx: {"old.py": (0, 90)})

    def blockers(**files: Any) -> list[str]:
        ctx = pr_gate._Ctx(tmp_path, ["old.py"], "remove dead code", files.get("planned", ["x.py"]), "base",
                           pr_gate.GateReport(), files.get("chosen", []))
        pr_gate._check_scope(ctx)
        pr_gate._check_destructive(ctx)
        return ctx.report.blockers

    assert blockers(planned=["old.py"]) == []
    only = blockers(chosen=["old.py"])
    assert len(only) == 1 and "removes far more" in only[0]


def test_github_reads_use_the_repo_name_the_tools_advertise(repo):
    runner = AgentRunner(ollama_base="http://localhost:11434", workspace_root=repo)
    calls: list[dict[str, Any]] = []

    class GitHub:
        async def read_repo_file_compat(self, **kw):
            calls.append(kw)

        async def list_branches_compat(self, **kw):
            calls.append(kw)

    runner.github = GitHub()
    asyncio.run(runner._dispatch_tool("github_read_repo_file", {"repo_name": "o/r", "path": "a"}))
    asyncio.run(runner._dispatch_tool("github_list_branches", {"repo_name": "o/r"}))
    assert [c["repo_name"] for c in calls] == ["o/r", "o/r"]


@pytest.mark.parametrize("label", ["FILE: only_there.txt", "FILE: Dockerfile", "**FILE:** `Dockerfile`", "### File: Makefile"])
def test_a_labelled_file_that_only_the_sandbox_has_still_owns_its_edit(repo, label):
    raw = EDIT.format(p="app.py", a="x = 1", b="x = 5") + f"\n{label}\n" + BLOCK.format(a="y = 2", b="y = 7")
    answer = sf.parse_answer(raw, "app.py", repo)
    assert len(answer.edits) == 1 and answer.others == [label.split()[-1].strip("`")]


def test_an_absolute_planned_path_is_in_scope(repo, monkeypatch):
    import agent.pr_gate as pr_gate

    seen: dict[str, Any] = {}
    monkeypatch.setattr(pr_gate, "run_pr_gate", lambda *_a, **kw: seen.update(kw) or pr_gate.GateReport())
    runner = AgentRunner(ollama_base="http://localhost:11434", workspace_root=repo)
    plan = AgentPlan.model_validate({"goal": "g", "steps": [
        {"id": 1, "description": "d", "files": [f"{repo.as_posix()}/app.py"], "type": "edit"}]})
    asyncio.run(runner._pr_blockers([{"status": "applied", "changed_files": ["app.py"]}], plan))
    assert seen["planned_files"] == ["app.py"]


def test_the_targets_own_edit_is_not_lost_behind_another_files(repo):
    (repo / "b.txt").write_text("one\n", encoding="utf-8")
    both = EDIT.format(p="b.txt", a="one", b="two") + "\n" + EDIT.format(p="app.py", a="x = 1", b="x = 5")
    script = Script([both, EDIT.format(p="app.py", a="x = 1", b="x = 5"), EDIT.format(p="b.txt", a="one", b="two")])
    result = _step(repo, script, ["app.py", "b.txt"])
    assert result["status"] == "applied" and "return only the change to app.py" in script.prompts["write"][1], result
    assert "x = 5" in (repo / "app.py").read_text() and (repo / "b.txt").read_text() == "two\n"


def test_a_comma_between_the_labels_is_not_part_of_the_name(repo):
    raw = EDIT.format(p="app.py", a="x = 1", b="x = 5").replace("FILE: app.py\nACTION", "FILE: `app.py`, ACTION")
    assert sf.parse_answer(raw, "other.py", repo).path == "app.py"


_LONG = "- **Agents work on the real code** (2026-12-24). The planner never saw the repository."


def test_the_start_of_a_long_line_is_enough_when_that_line_stays():
    """Production 2026-12-24: 5 of 6 steps done, then the changelog anchor "matched 0 places"."""
    start = "- **Agents work on the real code** (2026-12-24)."
    edit = (["## [Unreleased]", start], ["## [Unreleased]", "- **New** entry.", start])
    text, problem = sf._apply_edits([edit], f"## [Unreleased]\r\n{_LONG}\r\n- old\r\n")
    assert problem == "" and text == f"## [Unreleased]\r\n- **New** entry.\r\n{_LONG}\r\n- old\r\n"


@pytest.mark.parametrize("search,replace,text", [
    ([_LONG[:40]], ["- changed"], _LONG),                           # would drop or rewrite the unseen rest
    ([_LONG[:40]], ["new", _LONG[:40]], f"{_LONG}\n{_LONG}"),       # two candidates
    (["def f("], ["import x", "def f("], "def f(a, b):\n    pass"),  # too short to name one line
    (["other", _LONG[:40]], ["new", _LONG[:40]], f"head\n{_LONG}"),  # the lines before it differ
])
def test_a_line_start_is_refused_when_it_leaves_doubt(search, replace, text):
    assert sf._apply_edits([(search, replace)], text)[0] is None


async def test_the_judge_hears_which_files_the_executor_was_asked_to_pick(tmp_path):
    from agent.loop import AgentRunner
    from agent.models import AgentPlan

    plan = AgentPlan(goal="g", steps=[{"id": 1, "description": "fix it", "files": [], "type": "edit"}])
    step = {"step_id": 1, "status": "applied", "changed_files": ["a.py", "b.py"], "resolved_files": ["a.py", "c.py"]}
    brief = await AgentRunner(ollama_base="http://localhost:1", workspace_root=tmp_path)._judge_brief(plan, [step], [])
    line = next(row for row in brief.splitlines() if row.startswith("Picked by the executor"))
    assert "a.py" in line and "b.py" not in line and "c.py" not in line
    assert sf.files_left_open([step], ["a.py"]) == [] and sf.files_left_open([{**step, "status": "failed"}], []) == []


@pytest.mark.parametrize("search,replace,text,expected", [
    (["head", _LONG[:40]], ["head", "new", _LONG[:40]], f"head\r\n{_LONG}", f"head\r\nnew\r\n{_LONG}"),
    (["b"], ["b", "c"], "a\r\nb", "a\r\nb\r\nc"),
    (["b"], ["B"], "a\r\nb", "a\r\nB"),
    (["a", "b"], ["a", "x", "b"], "a\nb\r\nc\n", "a\nx\nb\r\nc\n"),  # mixed endings: quoted lines keep theirs
    (["b"], [], "a\r\nb\r\nc", "a\r\nc"),
    (["b"], [], "a\r\nb", "a"),
    (["b", "b"], ["b"], "a\nb\nb\nc", "a\nb\nc"),
])
def test_an_edit_keeps_every_line_ending(search, replace, text, expected):
    assert sf._apply_edits([(search, replace)], text) == (expected, "")


@pytest.mark.parametrize("search,replace,text,expected", [
    (["- **Agents work…"], ["- new", "- **Agents work…"], f"{_LONG}\n", f"- new\n{_LONG}\n"),
    (["", "- wrong"], ["", "- new", "- wrong"], f"{_LONG}\n", f"- new\n{_LONG}\n"),
    (["", "- wrong"], ["", "- new", "", "- wrong"], f"\r\n{_LONG}\r\n", f"\r\n- new\r\n\r\n{_LONG}\r\n"),
    (["- wrong", "- too"], ["- a", "- b", "- wrong", "- too"], "", "- a\n- b\n"),
])
def test_lines_added_under_a_heading_need_only_the_heading(search, replace, text, expected):
    """Production 2026-12-24: 2 of 3 steps done, then the changelog edit "matched 0 places"."""
    ending = "\r\n" if "\r" in text else "\n"
    head, other = f"intro{ending}## [Unreleased]{ending}", f"## [1.0]{ending}- x"
    edit = (["## [Unreleased]", *search], ["## [Unreleased]", *replace])
    assert sf._apply_edits([edit], head + text + other, "docs/changelog.md") == (head + expected + other, "")


@pytest.mark.parametrize("search,replace,text", [
    (["## A", "- wrong"], ["## A", "- new"], "## A\n- old"),                       # would replace an unseen line
    (["## A", "- wrong"], ["## A", "- wrong", "- new"], "## A\n- old"),            # added after a line not found
    (["## A", "- wrong"], ["## A", "- new", "- wrong"], "## A\n- old\n## A\n- b"),  # two such headings
    (["## A", "- wrong"], ["## B", "- new", "- wrong"], "## A\n- old"),            # changes the heading too
    (["## A", "- wrong"], ["## A", "- new", "- wrong"], "## A\r\n- old\r\n## A"),    # the same, other line endings
    (["## A", "- wrong"], ["## A", "- new", "- wrong"], "## A\n- new\n- old"),       # is already there
    (["## A", "- wrong"], ["## A", "- new", "- b", "- wrong"], "## A\n- b\n- old"),  # one of two is already there
    (["## A", "- wrong"], ["## A", "- wrong"], "## A\n- old"),                     # adds nothing
    (["## A", "- wrong"], ["## A", "+ b", "+ new", "- wrong"], "## A\n+ b"),        # the same with another marker
    (["## A", "- wrong"], ["## A", "1. b", "2. new", "- wrong"], "## A\n1. b"),
    (["## A", "x():"], ["## A", "@cache", "x():"], "```python\n## A\ny():\n```"),   # a comment in fenced code
    (["## A", "x():"], ["## A", "@cache", "x():"], "````\n```\n## A\n~~~\n````"),   # the inner fence closes nothing
])
def test_an_inexact_edit_under_a_heading_is_refused_when_it_leaves_doubt(search, replace, text):
    assert sf._apply_edits([(search, replace)], text, "docs/changelog.md")[0] is None


def test_a_repeated_sub_heading_is_no_duplicate_entry():
    edit = (["## A", "- wrong"], ["## A", "### Fixed", "- new", "- wrong"])
    text = "## A\n- old\n## B\n### Fixed\n- b"
    assert sf._apply_edits([edit], text, "CHANGELOG.md") == ("## A\n### Fixed\n- new\n- old\n## B\n### Fixed\n- b", "")


def test_a_copy_of_the_heading_in_fenced_code_is_no_second_one():
    edit = (["## A", "- wrong"], ["## A", "- new", "- wrong"])
    code = "~~~md\n## A\n~~~\n"
    assert sf._apply_edits([edit], f"{code}## A\n- old", "CHANGELOG.md") == (f"{code}## A\n- new\n- old", "")


def test_a_comment_in_code_is_not_a_heading():
    edit = (["## helpers", "def x():"], ["## helpers", "@cache", "def x():"])
    assert sf._apply_edits([edit], "## helpers\ndef b():\n    pass", "app.py")[0] is None


_OTHER = "- **Checks report what they found** (2026-12-24). A task that only asks for a check."


@pytest.mark.parametrize("search,replace,expected", [
    (["", "### Added", "- x"], ["", "### Added", "- new", "- x"], ["- new", _LONG, _OTHER]),  # no such sub-heading
    (["", "### Added"], ["", "### Added", "- new"], ["- new", _LONG, _OTHER]),
    (["", "### Fixed", "- x"], ["", "### Fixed", "- new", "- x"], ["- new", _LONG, _OTHER]),  # it is further down
    ([_LONG[:60]], ["- new", _LONG[:40]], ["- new", _LONG, _OTHER]),                 # one line, quoted in two lengths
    (["", _LONG[:60]], ["- new", _LONG[:60]], ["- new", _LONG, _OTHER]),             # a blank line that is not there
    ([_LONG[:60], _OTHER[:50]], [_LONG[:60], "- new", _OTHER[:50]], [_LONG, "- new", _OTHER]),
])
@pytest.mark.parametrize("top", [[], ["# Changelog", ""]])
def test_the_usual_ways_to_add_a_changelog_line_work(top, search, replace, expected):
    """Production 2026-12-25: 4 of 15 failed tasks stopped at their changelog edit."""
    edit = ([*top, "## [Unreleased]", *search], [*top, "## [Unreleased]", *replace])
    text = "\n".join(["intro", "## [Unreleased]", _LONG, _OTHER, "## [1.0]", "### Fixed", "- a"])
    done = "\n".join(["intro", "## [Unreleased]", *expected, "## [1.0]", "### Fixed", "- a"])
    assert sf._apply_edits([edit], text, "CHANGELOG.md") == (done, "")


@pytest.mark.parametrize("search,replace", [
    ([_LONG[:60], "- x"], ["- new", "- x"]),                              # drops a line
    ([_LONG[:60]], ["- new", _LONG[:60] + " Changed."]),                  # rewrites a line
    ([_LONG[:60], "- x"], ["- new", _LONG[:60], "- more", "- x"]),        # adds in two places
    ([_OTHER[:50], "- x"], [_OTHER[:50], "- new", "- x"]),                # that line does not follow the heading
    (["- x"], ["- new", _OTHER[:50], "- x"]),                             # repeats part of an entry
])
def test_a_changelog_edit_that_does_more_than_add_is_refused(search, replace):
    text = "\n".join(["## A", _LONG, _OTHER, "### Fixed", "- a"])
    assert sf._apply_edits([(["## A", *search], ["## A", *replace])], text, "CHANGELOG.md")[0] is None


def test_a_refused_edit_shows_what_really_follows_the_heading():
    text = f"## A\n{_LONG}\n{_OTHER}"
    problem = sf._apply_edits([(["## A", "- x"], ["## A", "- new"])], text, "CHANGELOG.md")[1]
    assert _LONG[:60] in problem and "SEARCH only the line '## A'" in problem
    problem = sf._apply_edits([(["## A", "- x"], ["## A", _LONG, "- x"])], text, "CHANGELOG.md")[1]
    assert "already in the file" in problem and "ACTION: none" in problem


_KEPT = """# Changelog

All notable changes.

## [Unreleased]

### Added

- a

### Fixed

- b

## [1.1.0]

### Fixed

- c

### Security

- d
"""


@pytest.mark.parametrize("quoted,above", [
    (["# Changelog", "", "## [Unreleased]"], "## [Unreleased]\n"),
    (["# Changelog", "", "## [Unreleased]", "", "### Fixed", ""], "- a\n\n### Fixed\n\n"),
    (["## [Unreleased]", "", "### Fixed"], "- a\n\n### Fixed\n"),
    (["## [1.1.0]", "", "### Fixed"], "## [1.1.0]\n\n### Fixed\n"),
    (["## [Unreleased]", "", "### Removed", ""], "## [Unreleased]\n\n"),  # stands nowhere in that section
])
def test_an_entry_lands_in_the_section_the_answer_names(quoted, above):
    text, problem = sf._apply_edits([([*quoted, "- x"], [*quoted, "- new", "- x"])], _KEPT, "CHANGELOG.md")
    assert problem == "" and f"{above}- new\n" in text and text.replace("- new\n", "") == _KEPT


@pytest.mark.parametrize("quoted,text", [
    (["## Unreleased", "", "### Security"], _KEPT),               # misspelt: the next heading is in a released version
    (["## [1.1.0]", "## [Unreleased]"], _KEPT),                   # not in this order
    (["# Changelog", "", "## Unreleased", "", "### Security"], _KEPT),  # the same with the title on top
    (["# Changelog", "", "## [1.2.0]", "", "### Security"], _KEPT),
    (["# Changelog", "", "## Unreleased"], _KEPT),
    (["## [Unreleased]", "### Removed", "#### Old", "### Fixed"], _KEPT),
])
def test_an_entry_is_refused_when_its_section_is_unclear(quoted, text):
    assert sf._apply_edits([([*quoted, "- x"], [*quoted, "- new", "- x"])], text, "CHANGELOG.md")[0] is None


@pytest.mark.parametrize("quoted", [["## Unreleased"], ["## Unreleased", "", "### Security"], ["## [1.2.0]"]])
@pytest.mark.parametrize("top", [[], ["# Changelog", ""]])
def test_a_refusal_never_points_to_another_section(top, quoted):
    edit = ([*top, *quoted, "- x"], [*top, *quoted, "- new", "- x"])
    problem = sf._apply_edits([edit], _KEPT, "CHANGELOG.md")[1]
    assert f"no heading {quoted[0]!r}" in problem and "'## [Unreleased]'" in problem
    assert "SEARCH only the line" not in problem


def test_only_a_changelog_title_is_passed_over():
    text = "# [Unreleased]\n- a\n# 1.1.0\n## Security\n- b\n"
    edit = (["# Unreleased", "## Security", "- x"], ["# Unreleased", "## Security", "- new", "- x"])
    assert sf._apply_edits([edit], text, "CHANGELOG.md")[0] is None


def test_a_sub_heading_that_repeats_in_its_section_means_the_first():
    """This repository's own changelog has 27 "### Fixed" below Unreleased."""
    edit = (["## [Unreleased]", "", "### Fixed", "- x"], ["## [Unreleased]", "", "### Fixed", "- new", "- x"])
    text = _KEPT.replace("### Added", "### Fixed")
    assert sf._apply_edits([edit], text, "CHANGELOG.md") == (text.replace("### Fixed\n", "### Fixed\n- new\n", 1), "")


def test_a_repeated_list_item_is_normal_outside_markdown():
    edit = (["  - uses: a@v1", "  - wrong"], ["  - uses: a@v1", "- uses: b@v1", "  - wrong"])
    problem = sf._apply_edits([edit], "- uses: b@v1\n  - uses: a@v1\n", "ci.yml")[1]
    assert "Copy the lines exactly" in problem and "already in the file" not in problem
