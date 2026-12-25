"""A new attempt is told that an earlier attempt's edits are not in the project."""
from __future__ import annotations

from agent import earlier_attempts
from agent.loop import AgentRunner
from agent.prompts import build_compaction_prompt, build_planning_prompt

STEPS = [{"step_id": 1, "status": "applied", "changed_files": ["a.py"], "description": "d"},
         {"step_id": 2, "status": "failed", "issues": ["SeoFixResult forbids extra fields"], "description": "e"}]


def _report(steps, pr_url=None):
    runner = AgentRunner.__new__(AgentRunner)
    return {"role": "assistant", "content": runner._build_report("Audit the site", steps, [], pr_url)}


def test_a_real_report_is_marked_and_the_stored_one_is_not():
    for steps in (STEPS, STEPS[:1]):  # failed, or finished without a pull request
        turn = _report(steps)
        before = dict(turn)
        marked = earlier_attempts.mark([turn])[0]
        assert "not in the project unless the files show them" in marked["content"].replace("\n", " ")
        assert marked["content"].endswith(before["content"]) and turn == before


def test_a_report_behind_a_reason_is_marked_too():
    turn = _report(STEPS)
    turn["content"] = "Not delivered: the checks failed.\n\n" + turn["content"]
    assert earlier_attempts.mark([turn])[0]["content"].endswith(turn["content"])
    assert earlier_attempts.mark([turn]) != [turn]


async def test_the_runner_gets_the_marked_conversation(tmp_path, monkeypatch):
    from runtimes.adapters import internal_agent
    from runtimes.base import TaskSpec

    seen = {}

    async def run(self, **kw):
        seen.update(kw)
        return {"steps": [], "summary": "ok", "report": "ok", "judge": {}, "commits": []}

    monkeypatch.setattr(internal_agent.AgentRunner, "run", run)
    turns = [_report(STEPS), {"role": "user", "content": "please retry"}]
    adapter = internal_agent.InternalAgentAdapter({})
    await adapter.execute(TaskSpec(task_id="t", instruction="x", workspace_path=str(tmp_path),
                                   context={"conversation": turns}))
    assert seen["history"] == earlier_attempts.mark(turns) and seen["history"] != turns


def test_everything_else_stays_as_it_is():
    turns = [_report(STEPS, "https://example.test/pull/1"),
             {"role": "user", "content": _report(STEPS)["content"]},
             {"role": "assistant", "content": "I think **Applied steps:** is a heading"},
             {"role": "assistant", "content": None}, {"role": "user", "content": "please retry"}]
    assert earlier_attempts.mark(turns) == turns and earlier_attempts.mark([]) == []


def test_the_note_reaches_the_plan_even_after_the_history_was_shortened():
    marked = earlier_attempts.mark([_report(STEPS)])
    for messages in (build_planning_prompt("Audit the site", marked), build_compaction_prompt(marked)):
        assert "not in the project unless" in messages[-1]["content"]
