"""A step whose own tests fail can read the failure and fix it (agent/step_repair.py)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from agent import step_repair
from agent.loop import AgentRunner
from agent.models import AgentPlan

EDIT = "FILE: {p}\nACTION: edit\n<<<<<<< SEARCH\n{a}\n=======\n{b}\n>>>>>>> REPLACE"
FAILURE = "Scoped tests failed for this change (in the sandbox):\nE   assert add(1, 1) == 2"


class Model:
    def __init__(self, writes: list[str], chosen: list[list[str]]):
        self.writes, self.chosen, self.prompts = iter(writes), iter(chosen), {"write": [], "choose": []}

    async def text(self, model: str, messages: list[dict[str, str]], role: str | None = None) -> str:
        if "executing ONE step" not in messages[0]["content"]:
            return '{"verdict":"APPROVED"}'
        self.prompts["write"].append(messages[1]["content"])
        return next(self.writes)

    async def json(self, model: str, messages: list[dict[str, str]], role: str | None = None) -> Any:
        system = messages[0]["content"]
        if system.startswith("Check syntax and logic"):
            return {"status": "pass", "issues": []}
        if system.startswith("Choose the project file"):
            self.prompts["choose"].append(messages[1]["content"])
            return {"files": next(self.chosen)}
        return {"tool": "finish", "args": {"reason": "ok"}}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    return tmp_path


def _run(repo: Path, model: Model, checks: list[list[str]]) -> tuple[dict[str, Any], list[list[str]]]:
    runner = AgentRunner(ollama_base="http://localhost:11434", workspace_root=repo)
    runner._chat_text, runner._chat_json = model.text, model.json  # type: ignore[method-assign]
    seen: list[list[str]] = []
    outcomes = iter(checks)

    async def check(changed: list[str]) -> list[str]:
        seen.append(sorted(set(changed)))
        issues = next(outcomes)
        runner._last_check_results = [{"check_id": "unit:pytest", "status": "failed" if issues else "passed"}]
        return issues

    async def plan(*_a: Any, **_k: Any) -> AgentPlan:
        return AgentPlan.model_validate({"goal": "g", "steps": [
            {"id": 1, "description": "test add", "files": ["test_calc.py"], "type": "create"}]})

    runner._empirical_verify_async, runner._generate_plan = check, plan  # type: ignore[method-assign]
    result = asyncio.run(runner.run(instruction="go", history=[], requested_model=None, auto_commit=False, max_steps=3))
    return result["steps"][0], seen


NEW_TEST = "FILE: test_calc.py\nACTION: create\n```python\nfrom calc import add\n\n\ndef test_add():\n    assert add(1, 1) == 2\n```"


def test_the_agent_reads_the_failure_and_fixes_the_code(repo):
    model = Model([NEW_TEST, EDIT.format(p="calc.py", a="    return a - b", b="    return a + b")], [["calc.py"]])
    step, checked = _run(repo, model, [[FAILURE], []])
    assert step["status"] == "applied" and step["description"] == "test add", step
    assert sorted(step["changed_files"]) == ["calc.py", "test_calc.py"] and step["resolved_files"] == ["calc.py"]
    assert "assert add(1, 1) == 2" in model.prompts["choose"][0] and "assert add(1, 1) == 2" in model.prompts["write"][1]
    # The whole step is checked again, not only the file the repair touched.
    assert checked == [["test_calc.py"], ["calc.py", "test_calc.py"]]
    assert (repo / "calc.py").read_text() == "def add(a, b):\n    return a + b\n"


def test_repairs_stop_after_two_and_the_step_still_fails(repo):
    edits = [EDIT.format(p="calc.py", a=f"    return a {a} b", b=f"    return a {b} b") for a, b in ("-*", "*/", "/%")]
    model = Model([NEW_TEST, *edits], [["calc.py"]] * 3)
    step, checked = _run(repo, model, [[FAILURE]] * 4)
    assert step["status"] == "failed" and step["failure_phase"] == "empirical_verification"
    assert len(checked) == 1 + step_repair.MAX_REPAIRS


def test_a_repair_that_gets_stuck_reports_the_failing_tests_too(repo):
    model = Model([NEW_TEST, "no idea", "no idea", "no idea", "no idea", "no idea", "no idea"], [["calc.py"]])
    step, _ = _run(repo, model, [[FAILURE]])
    assert step["status"] == "failed" and FAILURE in step["issues"] and len(step["issues"]) > 1
    assert step["changed_files"] == ["test_calc.py"]


def _failed(*checks: tuple[str, str], issue: str = "assert 0 == 2") -> dict[str, Any]:
    return {"status": "failed", "failure_phase": "empirical_verification", "issues": [issue], "changed_files": ["a.py"],
            "check_results": [{"check_id": c, "status": s} for c, s in checks]}


def _applied(*checks: tuple[str, str]) -> dict[str, Any]:
    return {**_failed(*checks), "status": "applied", "failure_phase": None, "issues": []}


COMPILED, NOT_COMPILED = ("static:py_compile", "passed"), ("static:py_compile", "failed")
TESTS_FAILED = _failed(COMPILED, ("unit:pytest", "failed"))


def _fake(results: list[dict[str, Any]], out_of_time: bool = False) -> tuple[dict[str, Any], int]:
    calls: list[dict[str, Any]] = []

    async def execute(step: dict[str, Any]) -> dict[str, Any]:
        calls.append(step)
        return results[len(calls) - 1]

    step = {"id": 1, "description": "d", "files": ["a.py"], "type": "edit"}
    return asyncio.run(step_repair.execute_with_repairs(step, execute, lambda _expected: out_of_time)), len(calls)


def test_only_failing_tests_are_repaired_and_only_in_time():
    failed = TESTS_FAILED
    assert _fake([{"status": "applied", "changed_files": ["a.py"]}])[1] == 1
    assert _fake([{"status": "failed", "issues": ["verifier said no"], "changed_files": []}])[1] == 1
    assert _fake([failed], out_of_time=True)[1] == 1
    assert _fake([failed, {**_applied(COMPILED, ("unit:pytest", "passed")), "changed_files": ["a.py", "a.py"]}])[0]["changed_files"] == ["a.py"]


def test_a_lost_brain_during_a_repair_is_still_an_outage():
    async def execute(step: dict[str, Any]) -> dict[str, Any]:
        if "failing_check" in step:
            raise RuntimeError("no brain")
        return {"status": "failed", "failure_phase": "empirical_verification", "issues": ["x"], "changed_files": ["a.py"]}

    with pytest.raises(RuntimeError, match="no brain"):
        asyncio.run(step_repair.execute_with_repairs({"id": 1}, execute, lambda _expected: False))


@pytest.mark.parametrize("after", [
    (COMPILED, ("unit:pytest", "unavailable")),  # the test file was emptied, or an import broken
    (COMPILED, ("unit:pytest", "not_run")),  # the test file is gone
    (),  # the sandbox died
])
def test_a_repair_that_stops_the_tests_from_running_does_not_pass(after):
    step, calls = _fake([TESTS_FAILED, _applied(*after), _applied(*after)])
    assert step["status"] == "failed" and step["failure_phase"] == "empirical_verification" and calls == 3
    assert "assert 0 == 2" in step["issues"] and "no longer ran" in step["issues"][0]


def test_the_next_repair_can_still_recover_from_that():
    step, _ = _fake([TESTS_FAILED, _applied(COMPILED, ("unit:pytest", "unavailable")),
                     _applied(COMPILED, ("unit:pytest", "passed"))])
    assert step["status"] == "applied"


def test_a_file_that_did_not_compile_needs_no_tests_unless_they_failed_too():
    broken = _failed(NOT_COMPILED)
    untested = _applied(COMPILED, ("unit:pytest", "not_run"))
    assert _fake([broken, untested])[0]["status"] == "applied"
    assert _fake([broken, _applied(COMPILED, ("unit:pytest", "unavailable")), untested])[0]["status"] == "failed"
    assert _fake([broken, TESTS_FAILED, untested])[0]["status"] == "failed"


def test_an_outage_reported_by_the_repair_pauses_the_run():
    from agent.run_resume import is_outage_step

    step, _ = _fake([TESTS_FAILED, {"status": "failed", "issues": ["no brain"], "changed_files": [], "outage": True}])
    assert is_outage_step(step) and step["changed_files"] == ["a.py"]


def test_the_judge_is_told_that_the_tests_failed_first():
    step, _ = _fake([TESTS_FAILED, _applied(COMPILED, ("unit:pytest", "passed"))])
    [note] = step_repair.notes_for_judge([step, {"status": "applied"}])
    assert "assert 0 == 2" in note and "weakened" in note


def test_a_repair_starts_only_if_one_as_long_as_the_last_attempt_still_fits():
    asked: list[float] = []

    async def execute(_step: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0.05)
        return TESTS_FAILED

    asyncio.run(step_repair.execute_with_repairs({"id": 1}, execute, lambda s: asked.append(s) or True))
    assert len(asked) == 1 and asked[0] >= 0.04
