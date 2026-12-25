"""A new attempt is told that an earlier attempt's edits are not in the project."""
from __future__ import annotations

from agent import earlier_attempts
from agent.loop import AgentRunner
from agent.plan_grounding import phrases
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


async def test_no_copy_of_a_report_reaches_the_plan_without_the_note(tmp_path, monkeypatch):
    """The task text repeats the last comments under "Task discussion", after the conversation."""
    from runtimes.adapters import internal_agent
    from tasks.models import Task, TaskComment
    from tasks.service import TaskExecutionCoordinator

    seen = {}

    async def run(self, **kw):
        seen.update(kw)
        return {"steps": [], "summary": "ok", "report": "ok", "judge": {}, "commits": []}

    monkeypatch.setattr(internal_agent.AgentRunner, "run", run)
    report, second = _report(STEPS)["content"], _report(STEPS)["content"] + "\n  - and more"
    said = [("agent:seo", report), ("agent:seo", second), ("agent:seo", report),
            ("u1", "My own words:\n" + report), ("u1", "please retry")]
    task = Task(owner_id="u1", title="Audit", comments=[TaskComment(author=a, body=b) for a, b in said])
    coordinator = TaskExecutionCoordinator(store=None, runtime_manager=None, workspace_root=str(tmp_path))
    spec = coordinator._build_spec(task, None)
    spec.workspace_path = str(tmp_path)
    await internal_agent.InternalAgentAdapter({}).execute(spec)
    prompt = build_planning_prompt(seen["instruction"], seen["history"])[-1]["content"]
    assert prompt.count("## Goal: Audit the site") == 8, "three reports and one quote, each twice"
    assert prompt.count("[Report of an earlier attempt") == 6, "a person's own comment is left alone"
    assert "whole task again" not in prompt, "a follow-up on finished work must not repeat it"
    assert task.comments[0].body == report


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


def test_the_note_takes_no_place_in_the_code_search_for_the_task_words():
    turn = _report(STEPS)
    text = f"Task title: Audit\n\nTask discussion:\n- agent:seo: {turn['content']}\n- u1: look at the robots file"
    marked = earlier_attempts.mark_text(text, [turn])
    assert marked != text and phrases(marked) == phrases(text)
    assert "SeoFixResult forbids extra fields" in phrases(marked)


def test_a_report_with_a_pull_request_is_not_marked_because_it_begins_like_another():
    lost, shipped = _report(STEPS[:1]), _report(STEPS[:1], "https://example.test/pull/1")
    assert shipped["content"].startswith(lost["content"])
    text = f"Task discussion:\n- agent:a: {shipped['content']}\n- agent:a: {lost['content']}\n\nReview context:\nx"
    marked = earlier_attempts.mark_text(text, [lost, shipped])
    assert marked.count("[Report of an earlier attempt") == 1 and shipped["content"] + "\n- agent:a: [Report" in marked
