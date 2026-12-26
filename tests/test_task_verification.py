"""Rule 49 — a task is done only with an independent verdict.

Covers the report built from an agent run (what was checked, what broke, what
got fixed), the state-machine gate, the direct-assignment path in the CEO
dispatcher, the live control, and POST /api/tasks/{id}/verification.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from packages.config import control_overrides, settings
from tasks.api import task_router
from tasks.models import Task, TaskStatus
from tasks.service import TaskWorkflowService
from tasks.store import TaskStore, set_task_store
from tasks.verification import (
    WAITING_REASON,
    TaskVerification,
    settle_success,
    verification_from_run,
)

RUN = {
    "steps": [
        {"description": "add retry", "status": "applied", "changed_files": ["a.py"],
         "resolved_issues": ["a.py: missing import of time"],
         "executed_checks": ["pytest -x tests/test_a.py: passed"],
         "check_results": [{"check_id": "unit:pytest", "status": "passed",
                            "files": ["a.py", "tests/test_a.py"]}]},
        {"description": "docs", "status": "applied", "changed_files": []},
    ],
    "judge": {"verdict": "APPROVED", "security": "PASS", "correctness": "PASS", "notes": "ok"},
    "commits": ["abc123"],
}


@pytest.fixture(autouse=True)
def _gate_on():
    control_overrides.apply_overrides({})
    yield
    control_overrides.apply_overrides({})


@pytest.fixture()
def store() -> TaskStore:
    s = TaskStore()
    set_task_store(s)
    return s


def _task(status: TaskStatus = TaskStatus.IN_PROGRESS) -> Task:
    return Task(owner_id="owner@x.com", title="t", status=status, agent_id="dev")


# ── report built from a run ──────────────────────────────────────────────────

def test_judge_approval_becomes_pass_with_checked_defects_and_fixes():
    v = verification_from_run(RUN)
    assert v.verdict == "PASS" and v.verifier == "agent:judge"
    assert any("passed the step verifier (1 file(s))" in c for c in v.checked)
    assert any("missing import of time" in d for d in v.defects_found)
    assert any("fixed on retry" in f for f in v.fixed)
    assert "Commit abc123" in v.evidence


@pytest.mark.parametrize("judge,expected", [
    ({"verdict": "APPROVED", "correctness": "WARN"}, "PASS+NOTES"),
    ({"verdict": "APPROVED_WITH_CONDITIONS"}, "PASS+NOTES"),
    ({"verdict": "REJECTED", "notes": "touches unplanned files"}, "FAIL"),
    ({"verdict": "BLOCKED"}, "FAIL"),
])
def test_judge_verdicts_map_onto_rule_49_verdicts(judge, expected):
    run = {"steps": RUN["steps"], "judge": judge}
    assert verification_from_run(run).verdict == expected


def test_no_judge_means_no_verdict():
    assert verification_from_run({"steps": [{"status": "applied"}]}) is None
    assert verification_from_run(None) is None


def test_an_approving_review_with_nothing_executed_is_not_a_pass():
    from tasks.verification import unbacked_note
    run = {"steps": [{"description": "x", "status": "applied", "changed_files": ["a.py"]}],
           "judge": {"verdict": "APPROVED"}}
    assert verification_from_run(run) is None
    assert "no tests or checks were run" in unbacked_note(run)
    assert unbacked_note(RUN) is None


def test_one_tested_step_cannot_back_an_untested_one():
    run = {"steps": [RUN["steps"][0], {"description": "y", "status": "applied", "changed_files": ["b.css"]}],
           "judge": {"verdict": "APPROVED"}}
    assert verification_from_run(run) is None


def test_one_passing_pytest_cannot_cover_an_unmatched_changed_python_file():
    run = {
        "steps": [{
            "description": "edit two modules", "status": "applied",
            "changed_files": ["a.py", "b.py"],
            "executed_checks": ["pytest -x tests/test_a.py: passed"],
            "check_results": [{
                "check_id": "unit:pytest", "status": "passed",
                "files": ["a.py", "tests/test_a.py"],
            }],
        }],
        "judge": {"verdict": "APPROVED"},
    }

    assert verification_from_run(run) is None


def test_executed_checks_are_listed_as_what_was_checked():
    assert any("ran pytest -x tests/test_a.py: passed" in c for c in verification_from_run(RUN).checked)


def test_rejection_notes_are_listed_as_a_defect():
    v = verification_from_run({"steps": [], "judge": {"verdict": "REJECTED", "notes": "breaks login"}})
    assert "Judge: breaks login" in v.defects_found


# ── the state-machine gate ───────────────────────────────────────────────────

def test_agent_cannot_mark_done_without_a_verdict():
    task = _task()
    TaskWorkflowService(store=TaskStore()).transition(task, TaskStatus.DONE, actor="agent:dev")
    assert task.status is TaskStatus.IN_REVIEW
    assert task.review_reason == WAITING_REASON
    assert task.completed_at is None


def test_agent_reaches_done_with_a_passing_verdict():
    task = _task()
    task.verification = verification_from_run(RUN)
    TaskWorkflowService(store=TaskStore()).transition(task, TaskStatus.DONE, actor="agent:dev")
    assert task.status is TaskStatus.DONE


def _reject():
    return TaskVerification(verdict="FAIL", verifier="agent:judge", defects_found=["breaks login"])


def test_a_judge_fail_sends_work_back_with_the_defects_as_a_comment():
    task = _task()
    task.verification = _reject()
    TaskWorkflowService(store=TaskStore()).transition(task, TaskStatus.DONE, actor="agent:dev")
    assert task.status is TaskStatus.IN_PROGRESS
    assert task.pending_agent_run is True
    assert any("breaks login" in c.body for c in task.comments)


def test_a_fail_logs_its_defects(caplog):
    caplog.set_level("INFO", logger="qwen-proxy")
    task = _task()
    task.verification = _reject()
    TaskWorkflowService(store=TaskStore()).transition(task, TaskStatus.DONE, actor="agent:dev")
    assert "Verification FAIL for" in caplog.text and "breaks login" in caplog.text


def test_repeated_fails_end_failed_not_in_review():
    # Operator 2026-10-15: work the verifier failed must never sit in the
    # review lane; after the rework budget it is FAILED, with the defects.
    wf = TaskWorkflowService(store=TaskStore())
    task = _task()
    for _ in range(2):
        task.verification = _reject()
        wf.transition(task, TaskStatus.DONE, actor="agent:dev")
        assert task.status is TaskStatus.IN_PROGRESS
    task.verification = _reject()
    wf.transition(task, TaskStatus.DONE, actor="agent:dev")
    assert task.status is TaskStatus.FAILED
    assert task.review_reason is None
    assert "breaks login" in task.error_message


def test_settle_success_never_parks_a_failed_run_in_review():
    task = _task()
    rejected = {"steps": [], "judge": {"verdict": "REJECTED", "notes": "wrong file"}}
    for _ in range(3):
        settle_success(task, rejected, actor="runtime:internal_agent")
    assert task.status is TaskStatus.FAILED and "wrong file" in task.error_message


def test_a_person_acting_resets_the_rework_budget():
    from tasks.verification import _automatic_failures
    wf = TaskWorkflowService(store=TaskStore())
    task = _task()
    for _ in range(2):
        task.verification = _reject()
        wf.transition(task, TaskStatus.DONE, actor="agent:dev")
    task.add_log("comment", actor="priya@x.com")
    assert _automatic_failures(task) == 0


def test_settle_success_requeues_a_rejected_ceo_run():
    task = _task()
    settle_success(task, {"steps": [], "judge": {"verdict": "REJECTED", "notes": "wrong file"}},
                   actor="runtime:internal_agent")
    assert task.status is TaskStatus.IN_PROGRESS
    assert task.pending_agent_run is True


def test_failed_verdict_from_review_sends_work_back():
    task = _task(TaskStatus.IN_REVIEW)
    task.review_reason = "x"
    task.verification = TaskVerification(verdict="FAIL", verifier="agent:judge")
    TaskWorkflowService(store=TaskStore()).transition(task, TaskStatus.DONE, actor="agent:dev")
    assert task.status is TaskStatus.IN_PROGRESS
    assert task.pending_agent_run is True


def test_a_person_marking_done_is_recorded_as_the_verifier():
    task = _task(TaskStatus.IN_REVIEW)
    task.review_reason = "x"
    TaskWorkflowService(store=TaskStore()).transition(task, TaskStatus.DONE, actor="priya@x.com")
    assert task.status is TaskStatus.DONE
    assert task.verification.verifier == "priya@x.com"
    assert task.verification.verdict == "PASS"


def test_control_off_restores_agent_self_completion():
    control_overrides.apply_overrides({"TASK_VERIFICATION_REQUIRED": "false"})
    assert settings.task_verification_required is False
    task = _task()
    TaskWorkflowService(store=TaskStore()).transition(task, TaskStatus.DONE, actor="agent:dev")
    assert task.status is TaskStatus.DONE


def test_control_is_live_and_on_by_default():
    from packages.config.control_registry import get_control

    assert get_control("TASK_VERIFICATION_REQUIRED").live is True
    assert settings.task_verification_required is True


# ── direct-assignment path (CEO dispatcher in backend/server.py) ────────────

def test_settle_success_with_judge_approval_is_done():
    task = _task()
    settle_success(task, {**RUN, "pr_url": "https://github.com/acme/app/pull/7"}, actor="runtime:internal_agent")
    assert task.status is TaskStatus.DONE
    assert task.verification.verdict == "PASS"


def test_settle_success_without_a_verdict_waits_in_review():
    task = _task()
    settle_success(task, {"steps": []}, actor="runtime:internal_agent")
    assert task.status is TaskStatus.IN_REVIEW
    assert task.review_reason == WAITING_REASON


# ── POST /api/tasks/{id}/verification ────────────────────────────────────────

def _client(email: str = "priya@x.com", role: str = "admin") -> TestClient:
    app = FastAPI()

    @app.middleware("http")
    async def inject_user(request: Request, call_next):
        request.state.user = SimpleNamespace(email=email, role=role)
        return await call_next(request)

    app.include_router(task_router)
    return TestClient(app)


@pytest.mark.asyncio
async def test_pass_on_a_waiting_task_completes_it_with_the_report(store):
    task = _task(TaskStatus.IN_REVIEW)
    task.review_reason = WAITING_REASON
    await store.create(task)
    body = {"verdict": "PASS", "checked": ["Ran the checkout flow on mobile"],
            "defects_found": ["Pay button overlapped"], "fixed": ["Pay button spacing"],
            "evidence": ["https://example.com/after.png"]}
    resp = _client().post(f"/api/tasks/{task.task_id}/verification", json=body)
    assert resp.status_code == 200, resp.text
    saved = resp.json()["task"]
    assert saved["status"] == "done"
    assert saved["verification"]["verifier"] == "priya@x.com"
    assert saved["verification"]["fixed"] == ["Pay button spacing"]


@pytest.mark.asyncio
async def test_fail_on_a_done_task_reopens_it_for_rework(store):
    task = _task(TaskStatus.DONE)
    await store.create(task)
    resp = _client().post(f"/api/tasks/{task.task_id}/verification",
                          json={"verdict": "FAIL", "defects_found": ["Totals wrong"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["task"]["status"] == "in_progress"
    assert resp.json()["requeued"] is True


@pytest.mark.asyncio
async def test_unknown_verdict_is_rejected(store):
    task = _task(TaskStatus.IN_REVIEW)
    task.review_reason = WAITING_REASON
    await store.create(task)
    resp = _client().post(f"/api/tasks/{task.task_id}/verification", json={"verdict": "LGTM"})
    assert resp.status_code == 422


def test_verification_requires_a_signed_in_user(store):
    app = FastAPI()
    app.include_router(task_router)
    resp = TestClient(app).post("/api/tasks/task_x/verification", json={"verdict": "PASS"})
    assert resp.status_code == 401


# ── regressions from the adversarial verification round ─────────────────────

def test_retry_retires_the_old_pass_so_new_work_needs_a_new_verdict():
    wf = TaskWorkflowService(store=TaskStore())
    task = _task()
    task.verification = verification_from_run(RUN)
    wf.transition(task, TaskStatus.DONE, actor="agent:dev")
    assert task.status is TaskStatus.DONE
    wf.retry(task, actor="priya@x.com")
    assert task.verification is None
    assert any(e.event_type == "verification_retired" for e in task.execution_log)
    wf.transition(task, TaskStatus.DONE, actor="agent:dev")
    assert task.status is TaskStatus.IN_REVIEW


def test_settle_success_ignores_a_verdict_from_earlier_work():
    task = _task()
    task.verification = verification_from_run(RUN)
    settle_success(task, {"steps": []}, actor="runtime:internal_agent")
    assert task.status is TaskStatus.IN_REVIEW
    assert task.verification is None


@pytest.mark.asyncio
async def test_an_agent_cannot_create_a_task_already_done():
    wf = TaskWorkflowService(store=TaskStore())
    task = Task(owner_id="o", title="t", status=TaskStatus.DONE)
    await wf.create_task(task, actor="agent:dev")
    assert task.status is TaskStatus.IN_REVIEW


@pytest.mark.asyncio
async def test_a_verdict_on_unfinished_work_is_refused(store):
    task = _task(TaskStatus.IN_PROGRESS)
    await store.create(task)
    resp = _client().post(f"/api/tasks/{task.task_id}/verification", json={"verdict": "PASS"})
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_fail_posts_the_defects_as_a_comment_for_the_rework_run(store):
    task = _task(TaskStatus.DONE)
    await store.create(task)
    resp = _client().post(f"/api/tasks/{task.task_id}/verification",
                          json={"verdict": "FAIL", "defects_found": ["Totals wrong"]})
    bodies = [c["body"] for c in resp.json()["task"]["comments"]]
    assert any("Totals wrong" in b for b in bodies)


@pytest.mark.parametrize("actor", ["agent:dev", "agent-123", "runtime:x", "system:cron", "ceo", "system", "judge:x",
                                   "internal_agent", "service:telegram", "api_key:abc"])
def test_software_actors_are_never_counted_as_the_human_verifier(actor):
    from tasks.verification import is_human_actor
    assert is_human_actor(actor) is False


@pytest.mark.parametrize("actor", ["priya@x.com", "64b7f0c2e1a2b3c4d5e6f7a8", "telegram_bot"])
def test_people_and_relayed_human_approvals_count(actor):
    from tasks.verification import is_human_actor
    assert is_human_actor(actor) is True


def test_ceo_dispatch_does_not_wipe_the_defects_settle_success_records():
    # Codex review on #1761: both direct-dispatch paths in backend/server.py
    # cleared error_message after settle_success, losing a FAIL's defects.
    import re
    from pathlib import Path

    src = Path(__file__).resolve().parents[1].joinpath("backend", "server.py").read_text()
    calls = [m.start() for m in re.finditer(r"settle_success\(task,", src)]
    assert len(calls) >= 2
    for at in calls:
        after = src[at:at + 400]
        assert "error_message = None if" not in after


# ── docs-only steps and the reason an approval does not count ────────────────
# Every code task must also edit CHANGELOG.md and docs/changelog.md (rule 34),
# and checks only run on Python files, so a docs step can never carry one.
# Requiring one anyway kept every agent task out of DONE.

def _changelog_step(files: list[str] | None = None) -> dict:
    return {"description": "changelog", "status": "applied",
            "changed_files": files or ["CHANGELOG.md", "docs/changelog.md"]}


def test_a_tested_code_change_with_a_changelog_step_is_a_pass():
    run = {"steps": [RUN["steps"][0], _changelog_step()], "judge": {"verdict": "APPROVED"}}
    assert verification_from_run(run).verdict == "PASS"


@pytest.mark.parametrize("files", [["docs/design/tick.md"], ["README.rst"], ["Docs/GUIDE.MD"]])
def test_documentation_steps_need_no_test_of_their_own(files):
    run = {"steps": [RUN["steps"][0], _changelog_step(files)], "judge": {"verdict": "APPROVED"}}
    assert verification_from_run(run).verdict == "PASS"


def test_a_docs_step_that_also_touches_code_still_needs_a_check():
    run = {"steps": [RUN["steps"][0], _changelog_step(["CHANGELOG.md", "b.py"])],
           "judge": {"verdict": "APPROVED"}}
    assert verification_from_run(run) is None


def test_a_docs_only_run_still_waits_for_a_person():
    run = {"steps": [_changelog_step()], "judge": {"verdict": "APPROVED"}}
    assert verification_from_run(run) is None


def test_unbacked_note_gives_the_check_result_instead_of_blaming_the_control():
    from tasks.verification import unbacked_note
    step = {"description": "x", "status": "applied", "changed_files": ["agent/tick.py"],
            "check_results": [{"check_id": "unit:pytest", "status": "unavailable",
                               "reason": "Tests could not run in the sandbox (exit 2)"}]}
    note = unbacked_note({"steps": [step], "judge": {"verdict": "APPROVED"}})
    assert "AGENT_EMPIRICAL_VERIFY" not in note
    assert "agent/tick.py" in note and "Tests could not run in the sandbox (exit 2)" in note


def test_unbacked_note_says_when_no_test_matches_the_changed_file():
    from tasks.verification import unbacked_note
    step = {"description": "x", "status": "applied", "changed_files": ["agent/tick.py"],
            "check_results": [{"check_id": "unit:pytest", "status": "not_run",
                               "reason": "no tests/test_<module>*.py matches the changed files"}]}
    note = unbacked_note({"steps": [step], "judge": {"verdict": "APPROVED"}})
    assert "no tests/test_<module>*.py matches" in note


def test_unbacked_note_names_the_control_only_when_it_is_off():
    from tasks.verification import unbacked_note
    run = {"steps": [{"description": "x", "status": "applied", "changed_files": ["a.py"]}],
           "judge": {"verdict": "APPROVED"}}
    assert "AGENT_EMPIRICAL_VERIFY" not in unbacked_note(run)
    control_overrides.apply_overrides({"AGENT_EMPIRICAL_VERIFY": "false"})
    assert "AGENT_EMPIRICAL_VERIFY is off" in unbacked_note(run)


@pytest.mark.parametrize("files", [["requirements.txt"], ["constraints.txt"], ["CMakeLists.txt"],
                                   ["CHANGELOG.md", "requirements.txt"]])
def test_dependency_and_build_files_still_need_a_check(files):
    run = {"steps": [RUN["steps"][0], _changelog_step(files)], "judge": {"verdict": "APPROVED"}}
    assert verification_from_run(run) is None


def test_a_docs_only_run_says_so_instead_of_asking_for_a_test():
    from tasks.verification import unbacked_note
    note = unbacked_note({"steps": [_changelog_step()], "judge": {"verdict": "APPROVED"}})
    assert "only documentation" in note and "Add a test" not in note


@pytest.mark.parametrize("steps", [
    [],
    [{"description": "look", "status": "applied", "changed_files": []}],
    [{"description": "x", "status": "failed", "changed_files": ["CHANGELOG.md"]}],
])
def test_a_run_that_changed_nothing_is_not_called_documentation(steps):
    from tasks.verification import unbacked_note
    note = unbacked_note({"steps": steps, "judge": {"verdict": "APPROVED"}})
    assert "no tests or checks were run" in note and "only documentation" not in note


# ── a result made of words must prove what it claims (operator, 2026-12-26) ──

def _words(unproven, files=(), **judge):
    step = {"description": "report", "status": "applied", "changed_files": list(files)}
    return {"steps": [step], "judge": {"verdict": "APPROVED_WITH_CONDITIONS", "unproven": unproven, **judge}}


@pytest.mark.parametrize("files", [(), ("docs/evaluation.md",)])
def test_an_unproven_claim_sends_a_report_back(files):
    """Production 2026-12-26: a report with a wrong date and made-up facts was Done "with notes"."""
    task = _task()
    settle_success(task, _words(["v0.40.22 is not out yet"], files), actor="runtime:internal_agent")
    assert task.status is TaskStatus.IN_PROGRESS and task.pending_agent_run is True
    assert "Not proven: v0.40.22 is not out yet" in task.comments[-1].body


def test_a_scheduled_report_that_could_not_read_its_data_is_not_done():
    raw = _words(["Which systems were removed: the data could not be read"], verdict="APPROVED")
    raw["steps"][0]["observations"] = [{"tool": "finish", "result": "Nothing could be read."}]
    task = _task()
    task.source, task.tags = "scheduler", ["report-only"]
    settle_success(task, raw, actor="runtime:internal_agent")
    assert task.status is TaskStatus.IN_PROGRESS
    raw["judge"]["unproven"] = []
    settle_success(task, raw, actor="runtime:internal_agent")
    assert task.status is TaskStatus.DONE


@pytest.mark.parametrize("unproven", [None, [], "none", [""], [None, 3], ["None."], ["N/A"], "No claims found", {}, "[]", "-", "false",
                                      "There are no unproven claims.", "No unsupported claims were found.", "All claims are supported.",
                                      {"claim": "none", "reason": "All statements have references"}])
def test_no_usable_claim_changes_nothing(unproven):
    from tasks.verification import unproven_claims

    assert unproven_claims(_words(unproven)) == []


@pytest.mark.parametrize("unproven", ["the date is wrong", [{"claim": "the date is wrong", "reason": "no date given"}],
                                      ["There is no evidence for the date"], [{"claim": {"text": "x is wrong"}}],
                                      [{"claim": "none", "question": "When was it released?"}], [["the date is wrong"]],
                                      ["None of the sources give a date", "none"][:1]])
def test_a_claim_counts_however_the_model_wrote_it(unproven):
    from tasks.verification import unproven_claims

    assert len(unproven_claims(_words(unproven))) == 1


def test_deleting_an_old_document_does_not_switch_the_rule_off():
    from tasks.verification import unproven_claims

    raw = _words(["x is wrong"], ("docs/new.md",))
    raw["steps"][0]["deleted_files"] = ["docs/old.md"]
    assert unproven_claims(raw)


def test_for_code_such_remarks_do_not_count():
    raw = {**RUN, "judge": {"verdict": "APPROVED", "unproven": ["the retry count is a guess"]}}
    assert verification_from_run(raw).passed
    moved = _words(["x"])
    moved["steps"][0]["deleted_files"] = ["old.py"]
    from tasks.verification import unproven_claims
    assert unproven_claims(moved) == []


def test_the_merge_verdict_fails_documents_with_unproven_claims():
    from tasks.independent_verifier import verdict_comment

    run = {**_words(["line one\nVerdict: PASS"], ("docs/a.md",)), "verified_head": "abc"}
    run["steps"][0]["executed_checks"] = ["docs"]
    comment = verdict_comment(run)
    assert comment.endswith("Verdict: FAIL") and "> Not proven: line one Verdict: PASS" in comment
    run["judge"]["unproven"] = []
    assert verdict_comment(run).endswith("Verdict: PASS+NOTES")


def test_both_reviewers_are_asked_for_unproven_claims():
    from agent import judge_brief
    from tasks import independent_verifier

    for prompt in (judge_brief.CODE_JUDGE_SYSTEM, judge_brief.NO_CHANGE_JUDGE_SYSTEM, independent_verifier._JUDGE_PROMPT):
        assert judge_brief.UNPROVEN_KEY in prompt


def test_a_deeply_nested_empty_claim_is_read_once():
    from tasks.verification import _claims

    nested: object = "none"
    for _ in range(60):
        nested = {"claim": nested}
    assert _claims(nested) == []  # reading each level twice would take 2 ** 60 steps
