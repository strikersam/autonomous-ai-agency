"""tests/test_task_self_repo_auto_commit.py — TaskExecutionCoordinator._build_spec
self-repo autonomous-shipping wiring.

Covers the follow-up fix: portfolio-materialized and ceo_direct GitHub-issue
tasks were being picked up and "executed" (agent plans/applies/verifies/judges)
but auto_commit defaulted to False and no repo_url/base_branch/github_token
were ever injected for self-repo (non-company) tasks — so the agent's file
changes sat in an ephemeral worktree that got deleted unconditionally after
the run. No commit, no push, no PR, ever. This tests that
_build_spec() now injects auto_commit=True + repo context for the task
types meant to ship code (portfolio_initiative / issue / quick_note), while
leaving report-only task types and company-bound tasks untouched.
"""
from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import patch

import pytest

from tasks.models import Task
from tasks.service import TaskExecutionCoordinator, TaskWorkflowService
from tasks.store import TaskStore


@pytest.fixture()
def coordinator() -> TaskExecutionCoordinator:
    store = TaskStore()
    return TaskExecutionCoordinator(
        store=store,
        workflow=TaskWorkflowService(store=store),
    )


# Stub GitHub credential for mocked calls (a named constant, not a literal
# default arg, so Bandit B107 "possible hardcoded password" doesn't fire).
STUB_GH_CREDENTIAL = "stub-gh-credential"


def _mock_gh(repo="owner/repo", token=STUB_GH_CREDENTIAL):
    return (
        patch("agent.agency._gh_repo", return_value=repo),
        patch("agent.agency._gh_token", return_value=token),
    )


@pytest.mark.parametrize("task_type", ["portfolio_initiative", "issue", "quick_note", "general"])
def test_ship_code_task_types_get_auto_commit_and_repo_context(coordinator, task_type):
    task = Task(owner_id="system", title="Fix the bug", task_type=task_type)
    repo_patch, token_patch = _mock_gh()
    with repo_patch, token_patch:
        spec = coordinator._build_spec(task, agent=None)

    assert spec.context["auto_commit"] is True
    assert spec.context["repo_url"] == "https://github.com/owner/repo"
    assert spec.context["base_branch"] == "master"
    assert spec.context["github_token"] == STUB_GH_CREDENTIAL


def _board_form_types() -> list[str]:
    """The types the board's "New task" form offers, read from the form itself."""
    form = Path(__file__).parents[1] / "frontend/src/v5/screens/TaskBoardScreen.jsx"
    offered = re.search(r"\{\[([^\]]+)\]\.map\(t => <option", form.read_text(encoding="utf-8"))
    assert offered, "the New task form no longer lists its types this way"
    return re.findall(r"'([^']+)'", offered.group(1))


@pytest.mark.parametrize("task_type", [*_board_form_types(), "repository_change"])
def test_a_task_a_person_creates_can_open_a_pull_request(coordinator, task_type):
    """Production 2027-01-01: the form's default type, "task", could not. The agent made the right
    edit three times, each was thrown away with its copy of the code, and the task ended as Failed."""
    task = Task(owner_id="system", title="Fix the runbook", task_type=task_type)
    repo_patch, token_patch = _mock_gh()
    with repo_patch, token_patch:
        spec = coordinator._build_spec(task, agent=None)
    assert spec.context.get("auto_commit") is True


def test_unknown_task_type_stays_report_only(coordinator):
    """Task types not in the ship-code set (e.g. "custom_research") must NOT get
    auto_commit — they stay report-only."""
    task = Task(owner_id="system", title="Research X", task_type="custom_research")
    repo_patch, token_patch = _mock_gh()
    with repo_patch, token_patch:
        spec = coordinator._build_spec(task, agent=None)

    assert "auto_commit" not in spec.context
    assert "repo_url" not in spec.context


def _scheduled(**changes):
    task = {"owner_id": "system", "title": "agency: Fix the bug", "task_type": "scheduled",
            "source": "scheduler", "tags": ["agency", "dev"], **changes}
    return Task(**task)


def test_work_the_agency_scheduled_for_itself_ships(coordinator):
    """Production 2026-12-25: an approved change of an "agency: ..." task reached no branch, yet it was Done."""
    repo_patch, token_patch = _mock_gh()
    with repo_patch, token_patch:
        spec = coordinator._build_spec(_scheduled(), agent=None)
    assert spec.context["auto_commit"] is True
    assert spec.context["repo_url"] == "https://github.com/owner/repo"


@pytest.mark.parametrize("changes,may_ship", [
    ({"tags": ["company-agency", "company:c1"]}, True),  # a company's work is not for the agency's own repository
    ({"company_id": "c1"}, True),
    ({"source": "playbook"}, True),                      # a step of a user's playbook
    ({}, False),                                         # the owner may not ship
])
def test_other_scheduled_work_stays_report_only(coordinator, changes, may_ship):
    repo_patch, token_patch = _mock_gh()
    with repo_patch, token_patch, patch("services.e2b_config.e2b_enabled", return_value=False):
        spec = coordinator._build_spec(_scheduled(**changes), agent=None, may_ship=may_ship)
    assert "auto_commit" not in spec.context and "github_token" not in spec.context


def test_a_scheduled_change_without_a_pull_request_is_no_success():
    from runtimes.adapters.delivery import assess_delivery

    run = {"did_work": True, "output": "report", "auto_commit": True, "task_type": "scheduled",
           "commits": ["c"], "judge_verdict": "APPROVED"}
    assert not assess_delivery(**run, changed_files=["a.py"], pr_url=None).success
    assert assess_delivery(**run, changed_files=["a.py"], pr_url="https://github.com/o/r/pull/1").success
    report = assess_delivery(**run, changed_files=[], pr_url=None)  # a report needs no pull request
    assert report.success and report.task_status is None


def test_hermes_hands_back_the_edits_it_kept():
    from services.hermes_server import _returned_metadata

    assert _returned_metadata({"edit_comments": ["diff"], "context": {"github_token": "x"}}) == {"edit_comments": ["diff"]}


def test_flag_off_falls_back_to_report_only(coordinator):
    """SELF_REPO_AUTO_COMMIT_ENABLED=false is the rollback lever — even with
    valid GitHub credentials, the task must stay report-only."""
    from packages.config import settings
    task = Task(owner_id="system", title="Fix the bug", task_type="issue")
    repo_patch, token_patch = _mock_gh()
    with repo_patch, token_patch, \
         patch.object(settings, "self_repo_auto_commit_enabled", "false"):
        spec = coordinator._build_spec(task, agent=None)

    assert "auto_commit" not in spec.context
    assert "repo_url" not in spec.context


def test_no_github_credentials_falls_back_to_report_only(coordinator):
    """If no GitHub repo/token is configured, the task must stay report-only
    rather than half-configuring auto_commit with nowhere to push."""
    task = Task(owner_id="system", title="Fix the bug", task_type="issue")
    with patch("agent.agency._gh_repo", return_value=""), \
         patch("agent.agency._gh_token", return_value=""):
        spec = coordinator._build_spec(task, agent=None)

    assert "auto_commit" not in spec.context
    assert "repo_url" not in spec.context


def test_gh_resolution_exception_falls_back_to_report_only(coordinator):
    """A resolution error (e.g. agent.agency import failure) must never crash
    _build_spec() — the task just stays report-only."""
    task = Task(owner_id="system", title="Fix the bug", task_type="portfolio_initiative")
    with patch("agent.agency._gh_repo", side_effect=RuntimeError("boom")):
        spec = coordinator._build_spec(task, agent=None)

    assert "auto_commit" not in spec.context


def test_company_bound_task_does_not_use_self_repo_path(coordinator):
    """A company's task goes to the company's repository or nowhere, never to the
    agency's own, even if its task_type matches the ship-code set
    (tests/test_company_tasks_open_prs.py covers the company side)."""
    task = Task(owner_id="system", title="Fix the bug", task_type="issue", company_id="co_123")
    repo_patch, token_patch = _mock_gh()
    with repo_patch, token_patch, patch("services.e2b_config.e2b_enabled", return_value=False):
        spec = coordinator._build_spec(task, agent=None)

    assert "auto_commit" not in spec.context
    assert "repo_url" not in spec.context


def test_agent_initiated_writes_to_master_are_blocked_by_autonomy_gate():
    """Belt-and-suspenders: even with auto_commit=True, the hard security
    control in agent/autonomy_gate.py must still refuse any agent-initiated
    write to master/main — this is what makes turning auto_commit on safe."""
    from agent.autonomy_gate import assert_agent_can_write, assert_agent_can_merge, AutonomyViolation

    with pytest.raises(AutonomyViolation):
        assert_agent_can_write("master", agent_initiated=True, action="push")
    with pytest.raises(AutonomyViolation):
        assert_agent_can_write("main", agent_initiated=True, action="push")
    with pytest.raises(AutonomyViolation):
        assert_agent_can_merge(agent_initiated=True)
    # A feature branch is fine.
    assert_agent_can_write("agent/task-abc123", agent_initiated=True, action="push")
