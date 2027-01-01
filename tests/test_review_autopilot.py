"""tasks/review_autopilot.py — a verifier clears the review queue (operator request 2026-10-12)."""

from __future__ import annotations

import pytest

from packages.config import control_overrides
from tasks import review_autopilot as ra
from tasks.models import Task, TaskStatus
from tasks.store import TaskStore
from tasks.verification import TaskVerification

PR = "https://github.com/acme/shop/pull/7"


@pytest.fixture(autouse=True)
def _controls():
    control_overrides.apply_overrides({})
    yield
    control_overrides.apply_overrides({})


@pytest.fixture
def store() -> TaskStore:
    return TaskStore()


def _parked(title: str = "Add retry to the webhook sender", **kw) -> Task:
    return Task(owner_id="o@x.com", title=title, description="Retry 3 times with backoff.",
                requires_approval=True, pending_agent_run=False, **kw)


def _in_review(**kw) -> Task:
    task = Task(owner_id="o@x.com", title="Fix the cart total", agent_id="dev",
                status=TaskStatus.IN_REVIEW, review_reason="Waiting", execution_approved=True, **kw)
    return task


def _judge(monkeypatch, verdict: str | None, calls: list | None = None):
    async def judge(task):
        if calls is not None:
            calls.append(task.task_id)
        return None if verdict is None else {"verdict": verdict, "notes": f"{verdict.lower()} because"}

    monkeypatch.setattr(ra, "_judge_plan", judge)


# ── before a run ─────────────────────────────────────────────────────────────

async def test_a_clear_task_is_approved_and_queued(store, monkeypatch):
    _judge(monkeypatch, "APPROVED")
    task = await store.create(_parked())
    result = await ra.run_review_autopilot(store)
    saved = await store.get(task.task_id)
    assert result.approved == 1
    assert saved.execution_approved and saved.status is TaskStatus.IN_PROGRESS and saved.pending_agent_run
    assert any(e.actor == ra.ACTOR and e.event_type == "review_autopilot_approved" for e in saved.execution_log)


async def test_a_sloppy_task_stays_for_a_person_with_the_reason_and_is_not_asked_again(store, monkeypatch):
    calls: list = []
    _judge(monkeypatch, "REJECTED", calls)
    task = await store.create(_parked("do stuff"))
    await ra.run_review_autopilot(store)
    await ra.run_review_autopilot(store)
    saved = await store.get(task.task_id)
    assert not saved.execution_approved and saved.status is not TaskStatus.WONT_DO
    assert any("Not approved automatically: rejected because" in c.body for c in saved.comments)
    assert calls == [task.task_id]  # judged once, then left alone


async def test_outward_facing_work_waits_for_a_person_with_autonomy_off(store, autonomy, monkeypatch):
    autonomy(False)
    calls: list = []
    _judge(monkeypatch, "APPROVED", calls)
    deploy = await store.create(_parked("Deploy v5", task_type="deploy"))
    risky = await store.create(_parked("Rotate keys", tags=["risk:secrets"]))
    await ra.run_review_autopilot(store)
    assert calls == []
    assert not (await store.get(deploy.task_id)).execution_approved
    assert not (await store.get(risky.task_id)).execution_approved


async def test_no_reviewer_model_leaves_the_task_for_the_next_pass(store, monkeypatch):
    _judge(monkeypatch, None)
    task = await store.create(_parked())
    await ra.run_review_autopilot(store)
    saved = await store.get(task.task_id)
    assert not saved.execution_approved and not saved.comments


async def test_control_off_does_nothing(store, monkeypatch):
    control_overrides.apply_overrides({"AGENCY_REVIEW_AUTOPILOT": "false"})
    calls: list = []
    _judge(monkeypatch, "APPROVED", calls)
    await store.create(_parked())
    result = await ra.run_review_autopilot(store)
    assert calls == [] and result.approved == 0


# ── after a run ──────────────────────────────────────────────────────────────

async def test_a_review_task_with_a_passing_verdict_is_completed(store):
    task = _in_review()
    task.verification = TaskVerification(verdict="PASS", verifier="agent:judge", checked=["pytest: passed"])
    await store.create(task)
    await ra.run_review_autopilot(store)
    assert (await store.get(task.task_id)).status is TaskStatus.DONE


def _verifier(monkeypatch, verdict: str, *, tests_passed: bool = True):
    from tasks import independent_verifier as iv

    async def verify(task, result):
        assert PR in result.output  # the stored output is what the verifier reads
        checks = ["pytest -x tests/test_cart.py (E2B sandbox): passed"] if tests_passed else []
        return {"judge": {"verdict": verdict, "notes": "looked at it"}, "pr_url": PR, "commits": [],
                "steps": [{"description": "change", "status": "applied", "changed_files": ["cart.py"],
                           "executed_checks": checks,
                           "check_results": ([{"check_id": "unit:pytest", "status": "passed",
                                               "files": ["cart.py", "tests/test_cart.py"]}]
                                             if tests_passed else [])}], "ui_evidence": []}

    monkeypatch.setattr(iv, "verify", verify)


async def test_a_linked_pr_that_the_verifier_passes_is_completed(store, monkeypatch):
    _verifier(monkeypatch, "APPROVED")
    task = await store.create(_in_review(result=f"Opened {PR}"))
    await ra.run_review_autopilot(store)
    saved = await store.get(task.task_id)
    assert saved.status is TaskStatus.DONE
    assert saved.verification.verdict == "PASS" and saved.verification.verifier == ra.ACTOR


async def test_a_linked_pr_without_proof_leaves_review_as_failed(store, monkeypatch):
    _verifier(monkeypatch, "APPROVED", tests_passed=False)  # approval with no tests run is not proof
    task = await store.create(_in_review(result=f"Opened {PR}"))
    await ra.run_review_autopilot(store)
    saved = await store.get(task.task_id)
    assert saved.status is TaskStatus.FAILED
    assert saved.error_message.startswith("The independent verifier did not pass it")


async def test_a_failed_verdict_never_stays_in_review(store):
    # Operator 2026-10-15: tasks the verifier failed were stuck in "Review".
    task = _in_review()
    task.verification = TaskVerification(verdict="FAIL", verifier="agent:judge", defects_found=["breaks login"])
    await store.create(task)
    result = await ra.run_review_autopilot(store)
    saved = await store.get(task.task_id)
    assert saved.status is TaskStatus.FAILED and "breaks login" in saved.error_message
    assert result.failed == 1


async def test_a_task_an_earlier_pass_left_in_review_is_moved_out(store):
    task = _in_review()
    task.add_log("left for a person", event_type=ra.DECLINED, actor=ra.ACTOR)
    await store.create(task)
    await ra.run_review_autopilot(store)
    assert (await store.get(task.task_id)).status is TaskStatus.FAILED


async def test_nothing_to_verify_and_no_agent_is_failed(store):
    task = _in_review()
    task.agent_id = None
    await store.create(task)
    await ra.run_review_autopilot(store)
    saved = await store.get(task.task_id)
    assert saved.status is TaskStatus.FAILED and "nothing the verifier can check" in saved.error_message


@pytest.mark.parametrize("tags,kind", [(["risk:high-change"], "general"), ([], "deploy")])
async def test_with_autonomy_verified_risky_work_is_done_and_unapproved_work_is_judged(
        store, autonomy, monkeypatch, tags, kind):
    autonomy(True)
    _judge(monkeypatch, "APPROVED")
    done = _in_review(task_type=kind, tags=tags)
    done.verification = TaskVerification(verdict="PASS", verifier="agent:judge")
    await store.create(done)
    waiting = await store.create(_parked("Deploy v5", task_type=kind, tags=tags))
    await ra.run_review_autopilot(store)
    assert (await store.get(done.task_id)).status is TaskStatus.DONE
    assert (await store.get(waiting.task_id)).execution_approved


async def test_the_reviewer_reads_the_instructions_and_the_comments():
    from tasks.models import TaskComment

    task = _parked(prompt="Edit agent/loop.py")
    task.comments.append(TaskComment(author="a", body="USEFUL: add a retry"))
    assert "Edit agent/loop.py" in ra._brief(task) and "USEFUL: add a retry" in ra._brief(task)


@pytest.mark.parametrize("tags,source,closed", [
    (["agency", "ceo-directive"], "scheduler", True), (["agency"], "scheduler", False), ([], "dashboard", False)])
async def test_a_declined_directive_is_closed_and_a_persons_task_goes_back_to_them(
        store, autonomy, monkeypatch, tags, source, closed):
    asked: list = []
    monkeypatch.setattr(ra.TaskExecutionCoordinator, "_notify_execution_gate", staticmethod(lambda t: asked.append(t)))
    autonomy(True)
    _judge(monkeypatch, "REJECTED")
    saved = await _after_pass(store, _parked(tags=tags, source=source))
    assert (saved.status is TaskStatus.WONT_DO) is closed and bool(asked) is not closed


async def test_a_decision_about_finished_work_is_no_approval_to_spend():
    from tasks.service import _approved_automatically

    task = _parked("Buy more credits")
    TaskWorkflow = ra.TaskWorkflowService
    TaskWorkflow(store=None).approve_execution(task, actor=ra.ACTOR, approved=True)
    task.add_log("Checkpoint rejected", event_type="approval_decision", actor="6a12d8523615e29a646002cb",
                 task_status=task.status, metadata={"checkpoint_id": "final", "approved": False})
    assert _approved_automatically(task)


async def test_outward_facing_review_tasks_stay_with_a_person_with_autonomy_off(store, autonomy):
    autonomy(False)
    task = _in_review(task_type="deploy")
    task.verification = TaskVerification(verdict="FAIL", verifier="agent:judge", defects_found=["x"])
    await store.create(task)
    await ra.run_review_autopilot(store)
    assert (await store.get(task.task_id)).status is TaskStatus.IN_REVIEW


async def test_a_review_task_with_nothing_to_check_gets_one_fresh_run(store):
    task = await store.create(_in_review(result="I fixed it."))
    await ra.run_review_autopilot(store)
    saved = await store.get(task.task_id)
    assert saved.status is TaskStatus.IN_PROGRESS and saved.pending_agent_run
    # Parked again later: no second automatic re-run.
    saved.status = TaskStatus.IN_REVIEW
    saved.pending_agent_run = False
    await store.update(saved)
    result = await ra.run_review_autopilot(store)
    assert result.requeued == 0
    after = await store.get(task.task_id)
    assert after.status is TaskStatus.FAILED and "still unverified after a fresh run" in after.error_message


async def test_the_fresh_run_gets_a_fresh_rework_budget():
    from tasks.verification import _automatic_failures

    task = _in_review()
    for _ in range(3):
        task.add_log("Independent verification FAILED", event_type="verification_failed", actor="system:x")
    assert _automatic_failures(task) == 3
    task.add_log("re-run", event_type=ra.REQUEUED, actor=ra.ACTOR)
    assert _automatic_failures(task) == 0


def test_control_is_live_high_risk_and_on_by_default():
    from packages.config.control_registry import get_control

    c = get_control("AGENCY_REVIEW_AUTOPILOT")
    assert c.live is True and c.default == "true"
    assert ra.enabled() is True


async def test_schedule_runs_one_pass_at_a_time_in_the_background(monkeypatch):
    import asyncio

    started: list = []
    gate = asyncio.Event()

    async def slow_pass(store=None):
        started.append(1)
        await gate.wait()

    monkeypatch.setattr(ra, "run_review_autopilot", slow_pass)
    monkeypatch.setattr(ra, "_running", None)
    ra.schedule()
    ra.schedule()  # still running: no second pass
    await asyncio.sleep(0)
    assert started == [1]
    gate.set()
    await asyncio.sleep(0)


async def test_a_person_deciding_mid_check_wins(store, monkeypatch):
    # Verifier finding 2026-10-12: the judge call takes minutes; a person who
    # rejected the task meanwhile must not be overwritten by a stale approval.
    from tasks.service import TaskWorkflowService

    task = await store.create(_parked())

    async def judge(t):
        fresh = await store.get(t.task_id)
        TaskWorkflowService(store=store).approve_execution(fresh, actor="priya@x.com", approved=False)
        await store.update(fresh)
        return {"verdict": "APPROVED", "notes": "fine"}

    monkeypatch.setattr(ra, "_judge_plan", judge)
    result = await ra.run_review_autopilot(store)
    saved = await store.get(task.task_id)
    assert saved.status is TaskStatus.WONT_DO and not saved.execution_approved
    assert result.approved == 0


async def test_a_person_acting_during_verification_wins(store, monkeypatch):
    from tasks import independent_verifier as iv

    task = await store.create(_in_review(result=f"Opened {PR}"))

    async def verify(t, r):
        fresh = await store.get(t.task_id)
        fresh.add_log("looked at it", event_type="comment_added", actor="priya@x.com")
        await store.update(fresh)
        return {"judge": {"verdict": "APPROVED"}, "steps": [{"status": "applied", "changed_files": ["a.py"],
                "executed_checks": ["pytest: passed"]}], "ui_evidence": [], "commits": []}

    monkeypatch.setattr(iv, "verify", verify)
    await ra.run_review_autopilot(store)
    assert (await store.get(task.task_id)).status is TaskStatus.IN_REVIEW


# ── an outside idea that is not useful ───────────────────────────────────────

def _evaluated(answer: str, *, approved: bool = True, tags=("portfolio", "research"), body: str | None = None) -> Task:
    from tasks.models import TaskComment

    task = _in_review(source="portfolio", tags=list(tags))
    task.add_log("start", event_type="execution_context", actor="a", task_status=task.status)
    quoted = "\n".join(f"> {line}" for line in answer.splitlines())
    task.comments.append(TaskComment(author="dev", body=body or f"## Goal: g\n\n### Findings\n**Read it**\n\n{quoted}"))
    if approved:
        task.add_log("approved, no tests", event_type="verification_unbacked", actor="a", task_status=task.status)
    return task


async def _after_pass(store, task: Task) -> Task:
    await store.create(task)
    await ra.run_review_autopilot(store)
    return await store.get(task.task_id)


@pytest.mark.parametrize("line", ["NOT USEFUL: Ollama decodes itself.", "**NOT USEFUL:** Ollama decodes itself.",
                                  "I read the source.\n\nNOT USEFUL: Ollama decodes itself.", "- NOT USEFUL: Ollama decodes itself.",
                                  "See https://github.com/ollama/ollama/pull/99\nNOT USEFUL: Ollama decodes itself.",
                                  "**NOT USEFUL: Ollama decodes itself.**", "NOT USEFUL: Ollama decodes itself.\n\n"])
async def test_an_idea_judged_not_useful_is_closed_with_its_reason(store, line):
    saved = await _after_pass(store, _evaluated(line))
    assert saved.status is TaskStatus.WONT_DO and saved.verification is None and not saved.pending_agent_run
    assert any(e.message.endswith("Ollama decodes itself.") for e in saved.execution_log)


async def test_a_useful_idea_gets_its_run_to_build_it(store):
    saved = await _after_pass(store, _evaluated("USEFUL: add a retry in agent/loop.py"))
    assert saved.status is TaskStatus.IN_PROGRESS and saved.pending_agent_run


@pytest.mark.parametrize("task", [
    lambda: _evaluated("NOT USEFUL: no", approved=False),
    lambda: _evaluated("NOT USEFUL: no", tags=("portfolio", "roadmap")),
    lambda: _evaluated("", body="## Goal: answer NOT USEFUL: when it does not fit"),
    lambda: _evaluated("NOT USEFUL: at first\nUSEFUL: after reading more"),
    lambda: _evaluated("NOT USEFUL: the whole engine\n- USEFUL: only the retry in agent/loop.py"),
    lambda: _evaluated("NOT USEFUL: the engine\n## USEFUL: only the retry"),
    lambda: _evaluated("NOT USEFUL: the engine\n> USEFUL: only the retry"),
    lambda: _evaluated("- USEFUL: if it speeds us up\n- NOT USEFUL: if Ollama does it\nI could not decide."),
    lambda: _evaluated("The template says NOT USEFUL: reason"),
], ids=["not approved", "our own work", "no findings", "changed its mind", "partly useful, list", "partly useful, heading", "partly useful, quote", "undecided", "only mentioned"])
async def test_nothing_else_is_closed_as_not_useful(store, task):
    assert (await _after_pass(store, task())).status is not TaskStatus.WONT_DO


async def test_a_persons_comment_after_the_report_keeps_the_task_open(store):
    from tasks.models import TaskComment

    task = _evaluated("NOT USEFUL: no")
    task.comments.append(TaskComment(author="o@x.com", body="Look again, I want this."))
    assert (await _after_pass(store, task)).status is not TaskStatus.WONT_DO


async def test_a_useful_idea_that_cites_another_projects_pull_request_is_still_built(store, monkeypatch):
    _verifier(monkeypatch, "APPROVED")  # PR stands for the other project's pull request
    saved = await _after_pass(store, _evaluated(f"See {PR}\nUSEFUL: add a retry in agent/loop.py"))
    assert saved.status is TaskStatus.IN_PROGRESS and saved.pending_agent_run


async def test_the_newest_pull_request_is_the_one_that_is_checked(store, monkeypatch):
    from tasks import independent_verifier as iv
    from tasks.models import TaskComment

    seen: list[str] = []

    async def verify(task, result):
        seen.append(ra._PR_RE.search(result.output).group(0))

    monkeypatch.setattr(iv, "verify", verify)
    task = _evaluated("See https://github.com/ollama/ollama/pull/99\nUSEFUL: add a retry")
    task.comments.append(TaskComment(author="dev", body=f"**PR:** {PR}"))
    await _after_pass(store, task)
    assert seen == [PR]


# ── full autonomy: one switch (operator, 2026-12-26) ─────────────────────────

@pytest.fixture
def autonomy(monkeypatch):
    from packages.config import settings

    def switch(on: bool) -> None:
        monkeypatch.setattr(settings, "agency_full_autonomy_raw", "true" if on else "false")
    return switch


async def test_a_useful_idea_is_sent_on_with_what_to_build(store, autonomy):
    autonomy(True)
    saved = await _after_pass(store, _evaluated("USEFUL: add a retry in agent/loop.py"))
    assert saved.status is TaskStatus.IN_PROGRESS and saved.pending_agent_run
    assert "Build it now" in saved.comments[-1].body and "USEFUL: add a retry in agent/loop.py" in saved.comments[-1].body


async def test_a_useful_idea_is_built_even_after_an_earlier_fresh_run_but_only_once(store, autonomy):
    autonomy(True)
    task = _evaluated("USEFUL: add a retry")
    task.execution_log.insert(0, task.execution_log[0].model_copy(update={"event_type": ra.REQUEUED}))
    assert (await _after_pass(store, task)).status is TaskStatus.IN_PROGRESS
    again = _evaluated("USEFUL: add a retry")
    for event in (ra.BUILD, ra.REQUEUED):
        again.execution_log.insert(0, again.execution_log[-1].model_copy(update={"event_type": event}))
    assert (await _after_pass(store, again)).status is TaskStatus.FAILED


async def test_with_autonomy_off_a_useful_idea_waits_for_a_person(store, autonomy):
    autonomy(False)
    saved = await _after_pass(store, _evaluated("USEFUL: add a retry"))
    assert saved.status is TaskStatus.IN_REVIEW and not saved.pending_agent_run
    assert (await _after_pass(store, _evaluated("NOT USEFUL: no"))).status is TaskStatus.WONT_DO


async def test_a_pull_request_the_verifier_fails_goes_back_twice_then_fails(store, autonomy, monkeypatch):
    autonomy(True)
    _verifier(monkeypatch, "REJECTED")
    task = _in_review(result=f"Opened {PR}")
    await store.create(task)
    seen = []
    for _ in range(3):
        await ra.run_review_autopilot(store)
        now = await store.get(task.task_id)
        seen.append(now.status)
        if now.status is TaskStatus.IN_PROGRESS:
            assert now.pending_agent_run and now.verification is None
            assert "Independent verification failed" in now.comments[-1].body
            now.status = TaskStatus.IN_REVIEW
            await store.update(now)
    assert seen == [TaskStatus.IN_PROGRESS, TaskStatus.IN_PROGRESS, TaskStatus.FAILED]


async def test_with_autonomy_off_a_failed_pull_request_fails_as_before(store, autonomy, monkeypatch):
    autonomy(False)
    _verifier(monkeypatch, "REJECTED")
    saved = await _after_pass(store, _in_review(result=f"Opened {PR}"))
    assert saved.status is TaskStatus.FAILED


@pytest.mark.parametrize("on,source,verdict,expected", [
    (True, "portfolio", "REJECTED", TaskStatus.WONT_DO), (True, "trend", "REJECTED", TaskStatus.WONT_DO),
    (True, "manual", "REJECTED", None), (False, "portfolio", "REJECTED", None), (True, "portfolio", "unsure", None),
])
async def test_only_the_agencys_own_rejected_ideas_are_closed(store, autonomy, monkeypatch, on, source, verdict, expected):
    autonomy(on)

    async def judge(task):
        return {"verdict": verdict, "notes": "too vague"}

    monkeypatch.setattr(ra, "_judge_plan", judge)
    task = Task(owner_id="o@x.com", title="Do something", agent_id="dev", source=source,
                tags=["research"], requires_approval=True)
    before = task.status
    await store.create(task)
    await ra.run_review_autopilot(store)
    assert (await store.get(task.task_id)).status is (expected or before)


def _by(author: str) -> dict:
    from tasks.models import TaskComment

    return {"tags": ["portfolio", "research"], "comments": [TaskComment(author=author, body="I want this one, please keep")]}


@pytest.mark.parametrize("kw,closed", [
    ({"source": "portfolio", "tags": ["portfolio", "research"]}, True),
    ({"source": "portfolio", **_by("agent:dev")}, True),
    ({"source": "portfolio", **_by("specialist:6aefc91c63fabe7f6074a977")}, True),
    ({"source": "portfolio", **_by("agent_4a117aa435edac28")}, True),
    ({"source": "portfolio", **_by("agent_smith@x.com")}, False),
    ({"source": "portfolio", "agent_id": "dev", **_by("dev")}, True),
    ({"source": "portfolio", "tags": ["portfolio", "now", "bug"]}, False),  # a GitHub issue with the label bug
    ({"source": "portfolio", "tags": ["portfolio", "now", "roadmap"]}, False),
    ({"source": "ceo_direct", "tags": ["quick-note"]}, False),  # a GitHub issue a person wrote
    ({"source": "portfolio", "tags": ["portfolio", "now", "manual"]}, False),  # added to the portfolio by hand
    ({"source": "portfolio", **_by("priya@x.com")}, False),
    ({"source": "trend", **_by("priya@x.com")}, False),
], ids=["idea", "agent comment", "specialist", "agent id", "person named agent", "own agent", "bug issue", "roadmap", "issue", "by hand", "portfolio comment", "trend comment"])
async def test_only_the_agencys_own_ideas_are_closed(store, autonomy, monkeypatch, kw, closed):
    autonomy(True)
    _judge(monkeypatch, "REJECTED")
    saved = await _after_pass(store, _parked(**kw))
    assert (saved.status is TaskStatus.WONT_DO) is closed


async def test_an_idea_a_person_retried_is_not_closed(store, autonomy, monkeypatch):
    autonomy(True)
    _judge(monkeypatch, "REJECTED")
    task = _parked(source="portfolio", tags=["portfolio", "research"])
    task.add_log("Retry", event_type="retry", actor="priya@x.com", task_status=task.status)
    assert (await _after_pass(store, task)).status is not TaskStatus.WONT_DO


async def test_approval_to_evaluate_is_not_approval_to_build(store, autonomy, monkeypatch):
    """Nobody but a person may approve a build that spends money."""
    from tasks.autonomy_triage import triage_gated_tasks

    autonomy(True)
    _judge(monkeypatch, "APPROVED")
    task = _evaluated("USEFUL: buy more credits and add an API key")
    task.add_log("gated", event_type="approval_gate_promoted", actor="system:dispatcher", task_status=task.status)
    saved = await _after_pass(store, task)
    assert saved.requires_approval and not saved.execution_approved
    for _ in range(2):
        await triage_gated_tasks(store)
        await ra.run_review_autopilot(store)
    saved = await store.get(task.task_id)
    assert not saved.execution_approved and saved.status is TaskStatus.IN_PROGRESS


async def test_a_harmless_build_needs_no_second_approval(store, autonomy):
    autonomy(True)
    assert (await _after_pass(store, _evaluated("USEFUL: add a retry in agent/loop.py"))).execution_approved


async def test_a_persons_task_without_an_agent_is_not_given_to_one(store, autonomy, monkeypatch):
    autonomy(True)
    _verifier(monkeypatch, "REJECTED")
    task = _in_review(result=f"Opened {PR}")
    task.agent_id = None
    saved = await _after_pass(store, task)
    assert saved.status is TaskStatus.FAILED and not saved.pending_agent_run


async def test_a_tag_a_person_adds_meanwhile_keeps_the_idea(store, autonomy, monkeypatch):
    autonomy(True)

    async def judge(task):
        fresh = await store.get(task.task_id)
        fresh.tags = [*fresh.tags, "manual"]  # tasks/api.py saves a tag without a log entry
        await store.update(fresh)
        return {"verdict": "REJECTED", "notes": "vague"}

    monkeypatch.setattr(ra, "_judge_plan", judge)
    assert (await _after_pass(store, _parked(source="portfolio", tags=["research"]))).status is TaskStatus.TODO


async def test_a_person_saving_at_the_last_moment_wins(store, autonomy, monkeypatch):
    autonomy(True)
    _judge(monkeypatch, "REJECTED")
    read = store.get_with_version

    async def read_then_a_person_saves(task_id):
        found = await read(task_id)
        theirs = await store.get(task_id)
        theirs.description = "Keep this"
        await store.update(theirs)
        return found

    monkeypatch.setattr(store, "get_with_version", read_then_a_person_saves)
    saved = await _after_pass(store, _parked(source="portfolio", tags=["research"]))
    assert saved.status is TaskStatus.TODO and saved.description == "Keep this"


async def test_update_if_replaces_only_the_version_it_read_in_mongo():
    class Collection:
        doc = {**_parked().model_dump(mode="json"), "updated_at": "2026-12-26T10:00:00+00:00"}

        async def find_one(self, query, projection):
            return dict(self.doc)

        async def replace_one(self, query, doc):
            hit = all(self.doc.get(k) == v for k, v in query.items())
            if hit:
                self.doc = doc
            return type("Result", (), {"matched_count": int(hit)})()

    class Mongo(TaskStore):
        _collection = Collection()

    store = Mongo()
    store._mode = "mongo"
    task, version = await store.get_with_version("x")
    assert await store.update_if(task, version) and not await store.update_if(task, version)


async def test_builds_share_the_limit_on_fresh_runs(store, autonomy):
    autonomy(True)
    for _ in range(ra._REQUEUES_PER_PASS + 1):
        await store.create(_evaluated("USEFUL: add a retry in agent/loop.py"))
    result = await ra.run_review_autopilot(store)
    assert result.requeued == ra._REQUEUES_PER_PASS


RISKY = "USEFUL: delete the users collection and add an API key"


async def test_a_fresh_run_of_an_unapproved_evaluation_cannot_build_something_risky(store, autonomy, monkeypatch):
    autonomy(True)
    _judge(monkeypatch, None)
    saved = await _after_pass(store, _evaluated(RISKY, approved=False))
    assert saved.status is TaskStatus.IN_PROGRESS and saved.requires_approval and not saved.execution_approved
    assert not any(e.event_type == ra.HELD for e in saved.execution_log)  # the reviewer decides, not a person
    harmless = await _after_pass(store, _evaluated("USEFUL: add a retry", approved=False))
    assert harmless.status is TaskStatus.IN_PROGRESS and harmless.execution_approved


@pytest.mark.parametrize("answer", [RISKY, "USEFUL: add a retry"])
async def test_with_autonomy_off_an_unapproved_proposal_waits(store, autonomy, answer):
    autonomy(False)
    saved = await _after_pass(store, _evaluated(answer, approved=False))
    assert saved.status is TaskStatus.IN_REVIEW and not saved.pending_agent_run


_WAITS = [("Buy more credits on OpenAI", True, True), ("Buy more credits on OpenAI", False, True),
          ("Rotate the API keys", True, False), ("Rotate the API keys", False, True),
          ("Delete old records from the database", True, False), ("Delete old records from the database", False, True)]


@pytest.mark.parametrize("title,on,waits", _WAITS)
async def test_spending_always_waits_for_a_person_and_the_rest_with_autonomy_off(
        store, autonomy, monkeypatch, title, on, waits):
    calls: list = []
    autonomy(on)
    _judge(monkeypatch, "APPROVED", calls)
    task = await store.create(_parked(title))
    await ra.run_review_autopilot(store)
    assert (await store.get(task.task_id)).execution_approved is not waits
    assert bool(calls) is not waits


@pytest.mark.parametrize("actor", [ra.ACTOR, "6a12d8523615e29a646002cb"])
@pytest.mark.parametrize("title,on,waits", _WAITS)
async def test_an_earlier_automatic_approval_does_not_let_such_a_task_run(
        store, autonomy, monkeypatch, title, on, waits, actor):
    from tasks.service import TaskExecutionCoordinator, TaskWorkflowService

    reached: list = []

    async def past_the_gate(*_a, **_k):
        reached.append(1)
        raise RuntimeError("stop here")

    autonomy(on)
    task = _parked(title, agent_id="dev")
    TaskWorkflowService(store=store).approve_execution(task, actor=actor, approved=True)
    await store.create(task)
    monkeypatch.setattr("tasks.service._brain_is_configured", past_the_gate)
    try:
        await TaskExecutionCoordinator(store=store, agent_store=object(), runtime_manager=object()).execute(task.task_id)
    except RuntimeError:
        pass
    runs = actor != ra.ACTOR or not waits
    assert bool(reached) is runs and (await store.get(task.task_id)).execution_approved is runs


# ── parked for the reviewer without a message: a person hears when that changes ──

@pytest.fixture
def parked(store, autonomy, monkeypatch):
    """Dispatch a task that the reviewer decides about; the messages to a person land in ``parked.asked``."""
    from tasks.service import TaskExecutionCoordinator

    async def dispatch(title="Rotate the API keys", task_id=None):
        if task_id is None:
            task_id = (await store.create(Task(owner_id="o@x.com", title=title, agent_id="dev", pending_agent_run=True,
                                               requires_approval=True))).task_id
        else:
            task = await store.get(task_id)
            task.pending_agent_run = True
            await store.update(task)
        await TaskExecutionCoordinator(store=store, agent_store=object(), runtime_manager=object()).execute(task_id)
        return task_id

    dispatch.asked = []
    monkeypatch.setattr(TaskExecutionCoordinator, "_notify_execution_gate",
                        staticmethod(lambda t: dispatch.asked.append(t.task_id)))
    autonomy(True)
    _judge(monkeypatch, None)  # no reviewer model answers
    return dispatch


async def test_a_task_the_reviewer_decides_about_sends_no_message(store, parked):
    await parked()
    for _ in range(3):
        await ra.run_review_autopilot(store)
    assert parked.asked == []


@pytest.mark.parametrize("off", ["AGENCY_FULL_AUTONOMY", "AGENCY_REVIEW_AUTOPILOT", "AGENCY_AUTO_TRIAGE"])
async def test_switching_off_asks_a_person_once_about_what_was_already_parked(store, parked, monkeypatch, off):
    from packages.config import settings

    task_id = await parked()
    attr = {"AGENCY_FULL_AUTONOMY": "agency_full_autonomy_raw", "AGENCY_AUTO_TRIAGE": "agency_auto_triage",
            "AGENCY_REVIEW_AUTOPILOT": "agency_review_autopilot_raw"}[off]
    monkeypatch.setattr(settings, attr, "false")
    for _ in range(3):
        await ra.run_review_autopilot(store)
    assert parked.asked == [task_id]  # by the pass itself, before anything dispatches the task again
    await parked(task_id=task_id)
    saved = await store.get(task_id)
    assert parked.asked == [task_id] and not saved.execution_approved
    assert "human approval" in saved.review_reason


@pytest.mark.parametrize("triage,every,killed,passes", [
    ("false", 10, False, 2), ("true", 0, False, 2), ("true", 10, False, 0), ("false", 10, True, 0)])
async def test_the_dispatcher_starts_the_pass_while_triage_is_off(store, monkeypatch, tmp_path, triage, every, killed, passes):
    from packages.config import autonomy_limits, settings
    from tasks.dispatcher import TaskDispatcher

    async def nothing(*_a, **_k):
        return None

    started: list = []
    monkeypatch.setattr(ra, "schedule", lambda s: started.append(s))
    monkeypatch.setattr(settings, "agency_auto_triage", triage)
    monkeypatch.setattr(settings, "agency_auto_triage_every_polls", every)
    monkeypatch.setattr(autonomy_limits, "kill_switch_engaged", lambda: killed)
    dispatcher = TaskDispatcher(workspace_root=str(tmp_path), store=store)
    for name in ("_ceo_triage", "_refresh_controls", "_recovery_tick", "_reconcile", "_auto_retry_blocked",
                 "_maybe_materialize_portfolio", "_run_retro"):
        monkeypatch.setattr(dispatcher, name, nothing)
    monkeypatch.setattr(dispatcher, "_free_slots", lambda *_a: 0)
    for _ in range(20):
        await dispatcher._poll_and_execute()
    assert len(started) == passes


async def test_dispatching_again_after_switching_off_asks_a_person(store, parked, autonomy):
    task_id = await parked()
    autonomy(False)
    await parked(task_id=task_id)
    await ra.run_review_autopilot(store)
    assert parked.asked == [task_id]


@pytest.mark.parametrize("on", [True, False])
async def test_a_declined_task_asks_a_person_once(store, parked, autonomy, monkeypatch, on):
    task_id = await parked("Improve things")
    autonomy(on)
    _judge(monkeypatch, "REJECTED")
    for _ in range(3):
        await ra.run_review_autopilot(store)
    await parked(task_id=task_id)
    assert parked.asked == [task_id]


async def test_a_comment_about_spending_after_parking_asks_a_person(store, parked):
    from tasks.models import TaskComment

    task_id = await parked()
    task = await store.get(task_id)
    task.comments.append(TaskComment(author="o@x.com", body="Buy more credits for it"))
    await store.update(task)
    await ra.run_review_autopilot(store)
    assert parked.asked == [task_id]


async def test_a_task_parked_before_this_was_recorded_is_not_asked_about_again(store, parked, autonomy):
    task = _parked("Rotate the API keys")
    task.add_log("Execution gated", event_type="approval_gate", actor="system:dispatcher", task_status=task.status,
                 metadata={"gate": "pre_execution", "token": "old"})
    await store.create(task)
    autonomy(False)
    await ra.run_review_autopilot(store)
    assert parked.asked == []


async def test_not_everybody_is_asked_about_at_once(store, parked, autonomy):
    for n in range(ra._MESSAGES_PER_PASS + 2):
        await parked(f"Rotate the API keys of service {n}")
    autonomy(False)
    await ra.run_review_autopilot(store)
    assert len(parked.asked) == ra._MESSAGES_PER_PASS
    await ra.run_review_autopilot(store)
    assert len(set(parked.asked)) == len(parked.asked) == ra._MESSAGES_PER_PASS + 2


async def test_unproven_work_goes_back_with_the_reason(store):
    """2026-12-31: a release task whose tests never ran was put in front of the operator to approve."""
    task = _in_review()
    task.add_log("The reviewing agent approved the change, but no tests or checks were run against it, so it is not "
                 "verified yet (rule 49). Check the result yourself.", event_type="verification_unbacked")
    await store.create(task)
    await ra.run_review_autopilot(store)
    saved = await store.get(task.task_id)
    assert saved.status is TaskStatus.IN_PROGRESS and saved.pending_agent_run
    said = saved.comments[-1].body
    assert "no tests or checks were run against it" in said and "yourself" not in said


async def test_the_reason_of_an_older_run_is_not_repeated(store):
    task = _in_review()
    task.add_log("old reason", event_type="verification_unbacked")
    task.add_log("started again", event_type="execution_context")
    await store.create(task)
    await ra.run_review_autopilot(store)
    assert (await store.get(task.task_id)).comments == []


async def test_finished_work_does_not_wait_for_the_judging_of_new_ideas(store, monkeypatch):
    done = await store.create(_in_review(result="I fixed it."))
    await store.create(_parked())
    seen: list = []

    async def judge(task):
        seen.append((await store.get(done.task_id)).status)
        return None

    monkeypatch.setattr(ra, "_judge_plan", judge)
    await ra.run_review_autopilot(store)
    assert seen == [TaskStatus.IN_PROGRESS]


async def test_judging_new_ideas_stops_after_a_while(store, monkeypatch):
    calls: list = []
    _judge(monkeypatch, None, calls)
    for _ in range(3):
        await store.create(_parked())
    monkeypatch.setattr(ra, "_GATE_SECONDS", -1)
    await ra.run_review_autopilot(store)
    assert calls == []


async def test_who_decides_about_finished_work(autonomy):
    risky = _in_review(tags=["risk:high-change"])
    autonomy(True)
    assert ra.agency_reviews(_in_review()) and ra.agency_reviews(risky)
    autonomy(False)
    assert ra.agency_reviews(_in_review()) and not ra.agency_reviews(risky)
    control_overrides.apply_overrides({"AGENCY_REVIEW_AUTOPILOT": "false"})
    assert not ra.agency_reviews(_in_review())


async def test_an_unproven_purchase_waits_for_a_person(store, autonomy):
    """Another run could pay a second time."""
    autonomy(True)
    task = _in_review(tags=["risk:spend"])
    await store.create(task)
    await ra.run_review_autopilot(store)
    assert (await store.get(task.task_id)).status is TaskStatus.IN_REVIEW
    assert not ra.agency_reviews(task)


async def test_the_kill_switch_leaves_finished_work_to_a_person(monkeypatch):
    monkeypatch.setenv("AGENCY_KILL_SWITCH", "true")
    assert not ra.agency_reviews(_in_review())


async def test_a_slow_reviewer_reaches_every_idea(store, monkeypatch):
    calls: list = []
    monkeypatch.setattr(ra, "_asked_at", {})
    _judge(monkeypatch, None, calls)
    ideas = {(await store.create(_parked(title=f"Idea {i}"))).task_id for i in range(4)}
    monkeypatch.setattr(ra, "_PLAN_CHECKS_PER_PASS", 2)
    await ra.run_review_autopilot(store)
    await ra.run_review_autopilot(store)
    assert len(calls) == 4 and set(calls) == ideas
