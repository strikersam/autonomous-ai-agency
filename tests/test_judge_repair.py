"""A change the final reviewer rejected is fixed and reviewed again; nothing passes without its approval."""
from __future__ import annotations

import pytest

from agent import judge_brief, judge_repair
from tests.test_task_resume_and_outage import DOWN, _repo, _Runner, _store  # noqa: F401 - _store is a fixture

NO = {"verdict": "REJECTED", "security": "PASS", "correctness": "FAIL", "notes": "The changelog claims too much."}
YES = {"verdict": "APPROVED", "security": "PASS", "correctness": "PASS", "notes": "ok"}


class _Reviewed(_Runner):
    """Verdicts in turn; step 4 and later are revisions."""

    def __init__(self, root, verdicts, *, revision=None, time_up=False, **kw):
        super().__init__(root, **kw)
        self.verdicts, self.revision, self.time_up = list(verdicts), revision, time_up
        self.seen, self.briefs = [], []

    async def _chat_json(self, model, messages, *a, **kw):
        self.briefs.append(messages[-1]["content"])
        verdict = self.verdicts.pop(0)
        if isinstance(verdict, Exception):
            raise verdict
        return dict(verdict)

    def _exploration_time_up(self, share=0.6, expected_s=0.0):
        return self.time_up

    async def _execute_step(self, goal, step, *a, **kw):
        if step["id"] <= 3:
            return await super()._execute_step(goal, step, *a, **kw)
        self.ran.append(step["id"])
        self.seen.append(step)
        if isinstance(self.revision, Exception):
            raise self.revision
        step["resolved_files"] = ["f1.md"]
        self.tools.apply_diff("f1.md", f"v{step['id']}")
        return {"step_id": step["id"], "description": "r", "observations": [], "changed_files": ["f1.md"],
                "status": self.revision or "applied", "issues": []}


async def test_a_rejected_change_is_fixed_and_reviewed_again(tmp_path):
    runner = _Reviewed(_repo(tmp_path / "a"), [NO, YES])
    result = await runner.go()
    assert runner.ran == [1, 2, 3, 4] and result["judge"]["verdict"] == "APPROVED"
    step = runner.seen[0]
    assert "claims too much" in step["review"] and step["carried_changes"] == ["f1.md", "f2.md", "f3.md"]
    assert "claims too much" not in runner.briefs[0] and "claims too much" in runner.briefs[1]
    assert (tmp_path / "a" / "f1.md").read_text(encoding="utf-8") == "v4"


async def test_it_stays_rejected_when_the_revisions_do_not_convince(tmp_path):
    runner = _Reviewed(_repo(tmp_path / "a"), [NO, NO, NO, YES])
    result = await runner.go()
    assert runner.ran == [1, 2, 3, 4, 5] and result["judge"]["verdict"] == "REJECTED"


async def test_a_failed_revision_ends_the_run_rejected(tmp_path):
    runner = _Reviewed(_repo(tmp_path / "a"), [NO, YES], revision="failed")
    result = await runner.go()
    assert result["judge"]["verdict"] == "REJECTED" and result["steps"][-1]["status"] == "failed"


async def test_no_time_for_the_fix_pauses_the_run_once(tmp_path):
    first = _Reviewed(_repo(tmp_path / "a"), [NO], time_up=True)
    assert (await first.go())["interrupted"] == "time_budget" and first.ran == [1, 2, 3]
    second = _Reviewed(_repo(tmp_path / "b"), [NO, YES])
    result = await second.go()
    assert second.ran == [4] and result["judge"]["verdict"] == "APPROVED", "only the fix is left to do"
    third = _Reviewed(_repo(tmp_path / "c"), [NO], time_up=True)
    third.resume = None
    assert "interrupted" not in await third.go()


async def test_no_brain_during_the_fix_or_its_review_pauses_the_run(tmp_path):
    first = _Reviewed(_repo(tmp_path / "a"), [NO], revision=RuntimeError(DOWN))
    assert (await first.go())["interrupted"] == "outage"
    second = _Reviewed(_repo(tmp_path / "b"), [NO, *[RuntimeError(DOWN)] * 3])
    assert (await second.go())["interrupted"] == "outage" and second.ran == [4]


@pytest.mark.parametrize("judge,steps", [
    (YES, [{"step_id": 1, "status": "applied", "changed_files": ["a"]}]),
    ({**NO, "verdict": "BLOCKED"}, [{"step_id": 1, "status": "applied", "changed_files": ["a"]}]),
    ({**NO, "notes": " "}, [{"step_id": 1, "status": "applied", "changed_files": ["a"]}]),
    (NO, [{"step_id": 1, "status": "applied", "changed_files": []}]),
    (NO, [{"step_id": 1, "status": "applied", "changed_files": ["a"]}, {"step_id": 2, "status": "skipped"}]),
])
def test_only_a_finished_change_with_reasons_is_revised(judge, steps):
    assert not judge_repair.can_be_revised(judge, steps, 0)


def test_a_check_that_used_run_code_is_judged_on_its_findings():
    def system(*tools):
        return judge_brief.judge_system([{"step_id": 1, "status": "applied", "observations": [
            {"tool": tool, "result": "x"} for tool in tools]}])

    assert system("run_code", "read_file") == judge_brief.NO_CHANGE_JUDGE_SYSTEM
    assert system("run_code", "write_file") == judge_brief.CODE_JUDGE_SYSTEM, "a proposed write is listed by name"


def _check(*observations, **step):
    return [{"step_id": 1, "status": "applied", "description": "check it", "observations": list(observations), **step}]


async def test_a_check_that_ran_commands_shows_the_judge_its_findings(tmp_path):
    from agent.models import AgentPlan

    plan = AgentPlan(goal="g", steps=[{"id": 1, "description": "check it", "files": [], "type": "analyze"}])
    steps = _check({"tool": "run_command", "result": "3 passed"})
    brief = await _Runner(tmp_path)._judge_brief(plan, steps, [])
    assert "3 passed" in brief and "could have made one" in brief and "Diff:" not in brief
    assert judge_brief.findings_for_judge([{**steps[0], "changed_files": ["a.py"]}], plan) == ""


def test_the_person_who_asked_gets_the_findings(tmp_path):
    runner = _Runner(tmp_path)
    steps = _check({"tool": "read_file", "result": "x"}, {"tool": "finish", "result": "app.py:3 is unused"})
    for text in (runner._build_report("g", steps, []), runner._build_summary("g", steps, [])):
        assert "app.py:3 is unused" in text
    assert "Findings" not in runner._build_report("g", _check({"tool": "finish", "result": "done inspecting"}), [])
    assert "Findings" not in runner._build_report("g", _check(*steps[0]["observations"], changed_files=["a.py"]), [])
