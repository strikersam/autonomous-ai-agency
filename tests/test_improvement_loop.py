"""Tests for agent/improvement_loop.py"""
from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


# Override the autouse conftest fixture that requires backend.server dependencies
# not available in the lightweight test environment for these unit tests.
@pytest.fixture(autouse=True)
def setup_database_moks(monkeypatch):  # noqa: PT004
    pass


from agent.improvement_loop import (
    DetectedIssue,
    ImprovementLoop,
    ImprovementLoopState,
    IssueCategory,
    IssueSeverity,
    get_improvement_loop,
    set_improvement_loop,
)


@pytest.fixture
def tmp_loop(tmp_path: Path) -> ImprovementLoop:
    """ImprovementLoop with a temp repo root and no _on_task callback."""
    return ImprovementLoop(repo_root=tmp_path, on_task=None, scan_interval_hours=24)


def test_detected_issue_to_instruction():
    issue = DetectedIssue(
        issue_id="tf_abc123",
        category=IssueCategory.TEST_FAILURE,
        severity=IssueSeverity.HIGH,
        title="Failing test: test_foo",
        description="test_foo failed",
        file_path="tests/test_foo.py",
    )
    inst = issue.to_instruction()
    assert "test_failure" in inst
    assert "Failing test: test_foo" in inst
    assert "tests/test_foo.py" in inst
    assert "docs/changelog.md" in inst


def test_detected_issue_as_dict():
    issue = DetectedIssue(
        issue_id="mt_deadbeef",
        category=IssueCategory.MISSING_TEST,
        severity=IssueSeverity.LOW,
        title="No coverage: foo.py",
        description="foo.py has no test",
    )
    d = issue.as_dict()
    assert d["issue_id"] == "mt_deadbeef"
    assert d["category"] == IssueCategory.MISSING_TEST
    assert d["resolved"] is False


def test_improvement_loop_state_round_trip(tmp_path: Path):
    state_file = tmp_path / ".claude" / "state" / "improvement-state.json"
    loop = ImprovementLoop(repo_root=tmp_path, scan_interval_hours=24)

    # Manually register an issue and save
    issue = DetectedIssue(
        issue_id="td_1234",
        category=IssueCategory.TODO_FIXME,
        severity=IssueSeverity.MEDIUM,
        title="FIXME in foo.py:12",
        description="Found FIXME",
    )
    loop._register_issue(issue)

    # Re-load from disk
    loop2 = ImprovementLoop(repo_root=tmp_path, scan_interval_hours=24)
    state = loop2.get_status()
    assert any(i["issue_id"] == "td_1234" for i in state["active_issues"])


def test_mark_resolved(tmp_loop: ImprovementLoop):
    issue = DetectedIssue(
        issue_id="tf_resolve_me",
        category=IssueCategory.TEST_FAILURE,
        severity=IssueSeverity.HIGH,
        title="Failing test: test_x",
        description="test_x fails",
    )
    tmp_loop._register_issue(issue)

    assert tmp_loop.mark_resolved("tf_resolve_me") is True
    assert tmp_loop.mark_resolved("nonexistent_id") is False

    status = tmp_loop.get_status()
    assert not any(i["issue_id"] == "tf_resolve_me" for i in status["active_issues"])
    assert any(i["issue_id"] == "tf_resolve_me" for i in status["resolved_issues"])
    assert status["issues_resolved"] == 1


def test_register_external_issue_dispatches_and_dedupes(tmp_path: Path):
    scheduled = []
    loop = ImprovementLoop(
        repo_root=tmp_path,
        on_task=lambda **kw: scheduled.append(kw),
        scan_interval_hours=24,
    )
    issue = DetectedIssue(
        issue_id="ext-1",
        category=IssueCategory.FEATURE_REQUEST,
        severity=IssueSeverity.HIGH,
        title="[#7] Add CSV export",
        description="Users want CSV export on the reports page",
    )

    assert loop.register_external_issue(issue) is True
    assert scheduled and scheduled[0]["instruction"]
    status = loop.get_status()
    assert status["issues_detected"] == 1
    assert any(i["issue_id"] == "ext-1" for i in status["active_issues"])

    duplicate = DetectedIssue(
        issue_id="ext-2",
        category=IssueCategory.FEATURE_REQUEST,
        severity=IssueSeverity.HIGH,
        title="[#7] Add CSV export",  # same title → deduped
        description="Different wording, same request",
    )
    assert loop.register_external_issue(duplicate) is False
    assert loop.get_status()["issues_detected"] == 1


def test_filter_new_issues_deduplicates(tmp_loop: ImprovementLoop):
    issue = DetectedIssue(
        issue_id="mt_dup",
        category=IssueCategory.MISSING_TEST,
        severity=IssueSeverity.LOW,
        title="No coverage: bar.py",
        description="bar.py has no test",
    )
    tmp_loop._register_issue(issue)

    # Same title again — should be filtered out
    duplicate = DetectedIssue(
        issue_id="mt_different_id",
        category=IssueCategory.MISSING_TEST,
        severity=IssueSeverity.LOW,
        title="No coverage: bar.py",  # same title
        description="bar.py still has no test",
    )
    new_issues = tmp_loop._filter_new_issues([duplicate])
    assert new_issues == []


def test_schedule_fix_calls_on_task(tmp_path: Path):
    calls: list[dict] = []

    def capture(**kwargs):
        calls.append(kwargs)

    loop = ImprovementLoop(repo_root=tmp_path, on_task=capture, scan_interval_hours=24)
    issue = DetectedIssue(
        issue_id="tf_sched",
        category=IssueCategory.TEST_FAILURE,
        severity=IssueSeverity.HIGH,
        title="Failing test: test_y",
        description="test_y fails",
    )
    loop._schedule_fix(issue)
    assert len(calls) == 1
    assert "fix:" in calls[0]["name"]
    assert "Failing test: test_y" in calls[0]["name"]
    assert "[test_failure]" in calls[0]["name"]
    assert "auto-improvement" in calls[0]["tags"]


def test_schedule_fix_no_callback(tmp_loop: ImprovementLoop):
    """Should not raise even with no on_task callback."""
    issue = DetectedIssue(
        issue_id="tf_noop",
        category=IssueCategory.TEST_FAILURE,
        severity=IssueSeverity.HIGH,
        title="Test failure",
        description="desc",
    )
    tmp_loop._schedule_fix(issue)  # should be a no-op


def test_scan_todo_fixme_empty(tmp_path: Path):
    """In an empty tmp dir, grep returns nothing — no issues."""
    (tmp_path / "sample.py").write_text("x = 1\n")
    loop = ImprovementLoop(repo_root=tmp_path, scan_interval_hours=24)
    issues = loop._scan_todo_fixme()
    assert issues == []


def test_scan_todo_fixme_finds_marker(tmp_path: Path):
    (tmp_path / "sample.py").write_text("# FIXME: this is broken\nx = 1\n")
    loop = ImprovementLoop(repo_root=tmp_path, scan_interval_hours=24)
    issues = loop._scan_todo_fixme()
    assert len(issues) >= 1
    assert issues[0].category == IssueCategory.TODO_FIXME


def test_singleton_round_trip():
    orig = get_improvement_loop()
    loop = ImprovementLoop(scan_interval_hours=24)
    set_improvement_loop(loop)
    assert get_improvement_loop() is loop
    # Restore original
    set_improvement_loop(orig)


def test_get_status_is_dict(tmp_loop: ImprovementLoop):
    status = tmp_loop.get_status()
    assert isinstance(status, dict)
    for key in ("active_issues", "resolved_issues", "scan_count", "issues_detected"):
        assert key in status


def test_scan_todo_fixme_ignores_the_word_outside_a_comment_marker(tmp_path: Path):
    """2026-10-15: all 9 markers filed were the enum, docstrings or the scanner's own regex."""
    (tmp_path / "noise.py").write_text(
        '"""Detects FIXME markers and TODO items."""\n'
        'TODO_FIXME = "todo_fixme"\n'
        'PATTERN = r"FIXME|TODO.?FIX|HACK.?URGENT"\n'
        '# TODO was not handled here, so the status stayed\n'
    )
    (tmp_path / "real.py").write_text("x = 1  # TODO(sam): handle retries\n# HACK: temporary\n")
    loop = ImprovementLoop(repo_root=tmp_path)

    found = {(i.file_path, i.line_number) for i in loop._scan_todo_fixme()}

    assert found == {("./real.py", 1), ("./real.py", 2)}


def test_scan_todo_fixme_skips_task_checkouts_and_installed_packages(tmp_path: Path):
    """2026-12-23: the agency filed markers from its own task clones and from .venv."""
    marker = "x = 1  # TODO: later\n"
    for folder in ("llm-task-clone-task_1-ab", "llm-task-copy-task_2-cd", "llm-task-wt-task_3",
                   ".venv/lib/python3.13/site-packages/multidict", "venv/lib", "node_modules/pkg", "agent"):
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / "mod.py").write_text(marker)

    issues = ImprovementLoop(repo_root=tmp_path)._scan_todo_fixme()

    assert [i.file_path for i in issues] == ["./agent/mod.py"]


def _known_marker(path: str, line: int = 1, **extra) -> DetectedIssue:
    return DetectedIssue(**{
        "issue_id": f"td_{path}", "category": IssueCategory.TODO_FIXME,
        "severity": IssueSeverity.MEDIUM, "title": f"Code marker in {path}:{line}",
        "description": "Unresolved marker", "file_path": path, "line_number": line, **extra})


def test_scan_forgets_markers_that_are_gone(tmp_path: Path):
    """2026-12-24: old findings from .venv stayed listed for good, and the CEO
    wrote new tasks about them every day."""
    for path, text in (("open.py", "# TODO: later\n"), ("fixed.py", "x = 1\n"),
                       (".venv/lib/pkg.py", "# TODO: theirs\n"),
                       ("llm-task-clone-task_1/mod.py", "# TODO: copy\n")):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    loop = ImprovementLoop(repo_root=tmp_path)
    for path in ("./open.py", "./fixed.py", "./deleted.py", "./.venv/lib/pkg.py",
                 "./llm-task-clone-task_1/mod.py"):
        loop._register_issue(_known_marker(path))
    reported = _known_marker("./fixed.py", title="Login is broken", issue_id="he_1")
    loop._register_issue(reported)

    loop._retire_solved_findings()

    status = loop.get_status()
    assert [i["title"] for i in status["active_issues"]] == ["Code marker in ./open.py:1", "Login is broken"]
    # Listed as resolved, or the durable copy would bring them back on the next start.
    assert len(status["resolved_issues"]) == status["issues_resolved"] == 4


def test_scan_cycle_retires_solved_markers(tmp_path: Path, monkeypatch):
    loop = ImprovementLoop(repo_root=tmp_path)
    loop._register_issue(_known_marker("./deleted.py"))
    for scan in ("_scan_test_failures", "_scan_todo_fixme", "_scan_missing_tests", "_scan_security"):
        monkeypatch.setattr(loop, scan, list)
    loop._scan_cycle()
    assert loop.get_status()["active_issues"] == []


def test_unreadable_file_keeps_its_marker(tmp_path: Path):
    (tmp_path / "folder.py").mkdir()  # reading a directory is an OSError, not "file gone"
    loop = ImprovementLoop(repo_root=tmp_path)
    loop._register_issue(_known_marker("./folder.py"))
    loop._retire_solved_findings()
    assert len(loop.get_status()["active_issues"]) == 1


def test_marker_after_a_lone_cr_is_kept(tmp_path: Path):
    """grep counts only LF, so the line numbers must be counted the same way."""
    (tmp_path / "mod.py").write_bytes(b"x = 'a\rb'\ny = 1\n# TODO: later\n")
    loop = ImprovementLoop(repo_root=tmp_path)
    (found,) = loop._scan_todo_fixme()
    loop._register_issue(found)
    loop._retire_solved_findings()
    assert len(loop.get_status()["active_issues"]) == 1


def test_missing_test_findings_are_retired_once_tested(tmp_path: Path):
    (tmp_path / "tests").mkdir()
    for name in ("bare.py", "covered.py"):
        (tmp_path / name).write_text("x = 1\n")
    loop = ImprovementLoop(repo_root=tmp_path)
    for issue in loop._scan_missing_tests():
        loop._register_issue(issue)
    (tmp_path / "tests" / "test_covered.py").write_text("")
    loop._retire_solved_findings()
    assert [i["title"] for i in loop.get_status()["active_issues"]] == ["No test coverage: bare.py"]


def test_odd_record_and_other_categories_do_not_stop_the_recheck(tmp_path: Path):
    loop = ImprovementLoop(repo_root=tmp_path)
    (tmp_path / "here.py").write_text("x = 1\n")
    loop._register_issue(_known_marker("./here.py", line_number="one"))
    loop._register_issue(_known_marker("./note.py", issue_id="gh-7"))  # a person's report
    loop._register_issue(_known_marker("./gone.py"))
    loop._retire_solved_findings()
    assert [i["file_path"] for i in loop.get_status()["active_issues"]] == ["./here.py", "./note.py"]


def test_marker_in_a_folder_with_a_colon_is_parsed(tmp_path: Path):
    out = MagicMock(stdout="./a:b/c.py:12:# TODO: keep: this\n")
    with patch("agent.improvement_loop.subprocess.run", return_value=out):
        (found,) = ImprovementLoop(repo_root=tmp_path)._scan_todo_fixme()
    assert (found.file_path, found.line_number) == ("./a:b/c.py", 12)


def _logged_error(title: str, hours_old: float, issue_id: str = "he_1") -> DetectedIssue:
    import time

    then = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hours_old * 3600))
    return DetectedIssue(issue_id=issue_id, category=IssueCategory.TODO_FIXME, severity=IssueSeverity.MEDIUM,
                         title=title, description="From the log", detected_at=then)


def test_a_logged_error_that_stayed_away_leaves_the_list(tmp_path: Path, monkeypatch):
    """2026-12-31: a Telegram error fixed five days earlier was still listed, and had become some 30 tasks."""
    from agent import self_healing

    monkeypatch.setattr(self_healing, "get_self_healing_agent", lambda: None)
    loop = ImprovementLoop(repo_root=tmp_path)
    loop._register_issue(_logged_error("Backend ERROR: llm-wiki \u2014 TELEGRAM_WEBHOOK_ENABLED is set", 49))
    loop._register_issue(_logged_error("Recurring operational failure (9x in 60m): timeout", 49, "ops-abc"))
    loop._register_issue(_logged_error("Backend ERROR: llm-wiki \u2014 a new one", 47, "he_2"))
    loop._register_issue(_logged_error("The login page is blank", 900, "he_3"))  # a person's report stays

    loop._retire_solved_findings()

    assert [i["title"] for i in loop.get_status()["active_issues"]] == [
        "Backend ERROR: llm-wiki \u2014 a new one", "The login page is blank"]


def test_a_logged_error_that_still_occurs_stays_listed(tmp_path: Path, monkeypatch):
    from agent import self_healing

    healer = self_healing.SelfHealingAgent()
    monkeypatch.setattr(self_healing, "get_self_healing_agent", lambda: healer)
    title = "Backend ERROR: llm-wiki \u2014 still broken"
    healer._make_event(source="manual", title=title, description="", severity="medium", signature="s")
    healer._events[0].created_at = "2026-01-01T00:00:00Z"
    loop = ImprovementLoop(repo_root=tmp_path)
    loop._register_issue(_logged_error(title, 900))
    healer.note_recurrence("s")
    loop._retire_solved_findings()
    assert len(loop.get_status()["active_issues"]) == 1

    healer._events[0].last_recurrence_at = None
    loop._retire_solved_findings()
    assert loop.get_status()["active_issues"] == []


def test_an_operational_failure_that_still_occurs_now_and_then_stays_listed(tmp_path: Path, monkeypatch):
    """Once an hour is too rare to be reported as an incident again."""
    from agent import improvement_loop, self_healing
    from agent.log_monitor import _record_operational
    from agent.operational_incidents import signature_for

    loop = ImprovementLoop(repo_root=tmp_path)
    monkeypatch.setattr(self_healing, "get_self_healing_agent", lambda: None)
    monkeypatch.setattr(improvement_loop, "get_improvement_loop", lambda: loop)
    mine = f"ops-{signature_for('qwen-proxy', 'LLM call timed out')}"
    loop._register_issue(_logged_error("Recurring operational failure (9x in 60m): timeout", 900, mine))
    loop._register_issue(_logged_error("Recurring operational failure (5x in 60m): refused", 900, "ops-def"))
    with loop._lock:  # a line logged while the list is being saved must not block
        _record_operational("qwen-proxy", "LLM call timed out")
    for _ in range(2):  # the time is kept with the entry
        loop._retire_solved_findings()
        assert [i["issue_id"] for i in loop.get_status()["active_issues"]] == [mine]


def test_a_failure_that_occurs_during_the_check_is_not_retired(tmp_path: Path, monkeypatch):
    from agent import self_healing

    loop = ImprovementLoop(repo_root=tmp_path)
    monkeypatch.setattr(self_healing, "get_self_healing_agent", lambda: None)
    loop._register_issue(_logged_error("Recurring operational failure (9x in 60m): timeout", 900, "ops-abc"))
    store_seen = loop._store_seen
    monkeypatch.setattr(loop, "_store_seen", lambda: (store_seen(), loop.note_seen("ops-abc")))
    loop._retire_solved_findings()
    assert [i["issue_id"] for i in loop.get_status()["active_issues"]] == ["ops-abc"]
