"""tests/test_sam_actions.py — SAM acts on the alerts bell instead of deflecting.

Regression: asked "look into the alerts and fix them", SAM replied "Please
review the alerts and take necessary actions" because its chat path had no
access to the alerts feed and no way to queue work.
"""

from __future__ import annotations

import asyncio

import pytest

import backend.server as server
import tasks.store as task_store_mod
from agent import sam_actions
from agent.sam import SamAgent
from tasks.store import TaskStore

USER_UTTERANCE = (
    "There are multiple errors which I am seeing that has been thrown on the "
    "alert I can can you please look into it and then fix them"
)

_FEED = [
    {"category": "error", "level": "error", "message": "Provider NVIDIA timed out after 30s",
     "created_at": "2026-09-25T10:00:00Z"},
    {"category": "error", "level": "error", "message": "Provider NVIDIA timed out after 45s",
     "created_at": "2026-09-25T09:59:00Z"},
    {"id": "alert-run-r1", "type": "error", "severity": "error", "title": "Run failed: r1",
     "message": "Execution failed", "created_at": "2026-09-25T09:58:00Z"},
    {"id": "alert-approval-r2", "type": "approval", "severity": "warning",
     "title": "Run awaiting approval: r2", "message": "", "created_at": ""},
    {"category": "quick_note", "message": "Quick-note queued", "created_at": ""},
]


@pytest.fixture
def store(monkeypatch) -> TaskStore:
    fresh = TaskStore()
    monkeypatch.setattr(task_store_mod, "_global_store", fresh)

    async def _feed(limit: int = 50) -> dict:
        return {"logs": list(_FEED)}

    monkeypatch.setattr(server, "_get_activity_impl", _feed)
    return fresh


@pytest.mark.parametrize("text,expected", [
    (USER_UTTERANCE, "fix"),
    ("SAM, fix the errors", "fix"),
    ("what alerts do I have?", "read"),
    ("create a task to fix the CI pipeline", None),
    ("what's the agency status", None),
])
def test_detect_alert_intent(text, expected):
    assert sam_actions.detect_alert_intent(text) == expected


def test_fix_request_queues_runnable_tasks(store):
    reply = asyncio.run(SamAgent().process_command(USER_UTTERANCE, owner_id="u1"))

    tasks = list(store._mem.values())
    # Two timeouts differ only in a number -> one fix task; plus the failed run.
    # The approval and the quick-note are not fixable errors.
    assert len(tasks) == 2
    assert all(t["pending_agent_run"] is True for t in tasks)
    assert all(t["owner_id"] == "u1" and "alert-fix" in t["tags"] for t in tasks)
    assert "queued 2 fix tasks" in reply
    assert "review the alerts" not in reply.lower()


def test_repeat_fix_request_does_not_duplicate(store):
    agent = SamAgent()
    asyncio.run(agent.process_command(USER_UTTERANCE, owner_id="u1"))
    reply = asyncio.run(agent.process_command("fix the alerts", owner_id="u1"))

    assert len(store._mem) == 2
    assert "already had a fix task" in reply


def test_read_request_summarises_without_creating_tasks(store):
    reply = asyncio.run(SamAgent().process_command("what alerts do I have?"))

    assert store._mem == {}
    assert "3 open alerts" in reply


def test_no_fixable_alerts(store, monkeypatch):
    async def _empty(limit: int = 50) -> dict:
        return {"logs": []}

    monkeypatch.setattr(server, "_get_activity_impl", _empty)
    reply = asyncio.run(SamAgent().process_command("fix the alerts"))

    assert store._mem == {}
    assert "nothing broken" in reply


def test_feed_failure_is_reported_not_raised(store, monkeypatch):
    async def _boom(limit: int = 50) -> dict:
        raise RuntimeError("db down")

    monkeypatch.setattr(server, "_get_activity_impl", _boom)
    reply = asyncio.run(SamAgent().process_command("fix the alerts"))

    assert "couldn't reach the alerts feed" in reply


def test_capacity_alerts_are_not_turned_into_agent_tasks() -> None:
    """A rate limit is not a defect an agent can fix; queueing one burns capacity."""
    from agent.sam_actions import SamAlert

    for title, message in [
        ("Task blocked", "Brain capacity exhausted after 5 attempts: All brain providers exhausted"),
        ("Task blocked", "No runtime available after 5 attempts: groq HTTP 429: rate limited (quota exhausted)"),
        ("Provider error", "All 1 brain provider attempt(s) failed: nvidia: nvidia HTTP 429"),
    ]:
        alert = SamAlert(title=title, message=message, kind="error", severity="error")
        assert alert.is_capacity and not alert.fixable, (title, message)


def test_real_defect_alerts_stay_fixable() -> None:
    from agent.sam_actions import SamAlert

    alert = SamAlert(title="CI failed", message="tests/test_x.py::test_y AssertionError", kind="ci", severity="error")
    assert not alert.is_capacity and alert.fixable


def test_alerts_that_only_mention_rate_limiting_stay_fixable() -> None:
    """A disabled rate limiter or a failing rate-limit test is a real defect."""
    from agent.sam_actions import SamAlert

    for kind, message in [
        ("security", "RATE_LIMIT_RPM unset: rate limit disabled in production"),
        ("ci", "test_proxy_rate limit middleware returns 500 on burst"),
        ("ci", "test_rate_limited_requests_return_429: expected HTTP 429 got 200"),
        ("error", "Proxy returns 429 Too Many Requests for every authenticated user (limiter bug)"),
    ]:
        alert = SamAlert(title="Alert", message=message, kind=kind, severity="error")
        assert not alert.is_capacity and alert.fixable, message


def test_marker_text_quoted_inside_a_defect_report_stays_fixable() -> None:
    """A failing test's name or a limiter bug can contain the same words."""
    from agent.sam_actions import SamAlert

    for kind, message in [
        ("ci", "test_rate_limit_exceeded: expected HTTP 429, got 200"),
        ("security", "Unauthenticated requests succeed while rate limited"),
        ("error", "Users report they are rate limited after one request (limiter key collision)"),
        ("ci", 'expected "HTTP 429: rate limited", got HTTP 200'),
        ("ci", 'assertion failed: "All brain providers exhausted" not in response.text'),
        ("error", "Error code: 429 - {'error': 'rate_limit_exceeded'}"),
    ]:
        alert = SamAlert(title="Alert", message=message, kind=kind, severity="error")
        assert not alert.is_capacity and alert.fixable, message


def test_the_provider_form_is_capacity() -> None:
    from agent.sam_actions import SamAlert

    alert = SamAlert(title="x", message="groq HTTP 429: rate limited (quota exhausted)", kind="error", severity="error")
    assert alert.is_capacity and not alert.fixable


def test_the_coordinators_own_block_messages_are_not_fix_tasks() -> None:
    """Exactly what tasks/service.py emits after it has retried five times."""
    from agent.sam_actions import SamAlert

    for message in [
        "Task blocked \u2014 brain capacity exhausted after 5 retries",
        "Task blocked \u2014 no runtime available after 5 retries",
        "Task blocked \u2014 transient provider/sandbox error after 5 retries",
    ]:
        alert = SamAlert(title="Task blocked", message=message, kind="error", severity="error")
        assert alert.is_capacity and not alert.fixable, message


def test_there_is_one_marker_list() -> None:
    """A second assignment once silently overrode the intended list."""
    from pathlib import Path

    import agent.sam_actions as module

    assert Path(module.__file__).read_text(encoding="utf-8").count("_CAPACITY_ALERT_MARKERS = (") == 1


async def test_fix_alerts_says_so_when_every_alert_is_capacity(monkeypatch) -> None:
    import agent.sam_actions as actions

    async def only_capacity(limit: int = 50):
        return [actions.SamAlert(title="Task blocked", message="Task blocked \u2014 brain capacity exhausted after 5 retries",
                                 kind="error", severity="error")]

    monkeypatch.setattr(actions, "fetch_alerts", only_capacity)
    spoken = await actions.fix_alerts("system:ceo")
    assert "capacity" in spoken and "queued nothing" in spoken
    assert "nothing broken" not in spoken


@pytest.mark.parametrize(
    "message",
    [
        'Task failed: "All brain providers exhausted"',
        '{"error": "All brain providers exhausted", "detail": "HTTP 429: rate limited"}',
        'RuntimeError("All brain providers exhausted")',
        'message="Brain capacity exhausted"',
        'detail: "all configured LLM providers failed"',
        '"HTTP 429: rate limited" from nvidia',
    ],
)
def test_a_capacity_alert_that_quotes_the_provider_error_is_still_capacity(message: str) -> None:
    from agent.sam_actions import SamAlert

    alert = SamAlert(title="Task failed", message=message, kind="error", severity="error")
    assert alert.is_capacity and not alert.fixable


def test_failover_exhausted_log_line_is_capacity() -> None:
    """The failover's own log text was not a marker, so each outage became a fix task."""
    alert = sam_actions.SamAlert(
        title="brain_failover: all 12 provider(s) exhausted (ollama, nvidia, tokenin, groq, cer",
        message="brain_failover: all 12 provider(s) exhausted (ollama, nvidia) — nvidia blocked by inference policy",
        kind="", severity="error",
    )
    assert alert.is_capacity and not alert.fixable


def test_one_outage_with_different_provider_lists_has_one_fingerprint() -> None:
    a = sam_actions.SamAlert(title="brain_failover: all 12 provider(s) exhausted (ollama, nvidia, groq, cer",
                 message="x", kind="", severity="error")
    b = sam_actions.SamAlert(title="brain_failover: all 9 provider(s) exhausted (ollama, nvidia, groq, moon",
                 message="x", kind="", severity="error")
    assert a.fingerprint() == b.fingerprint()


def test_distinct_parenthesised_details_keep_distinct_fingerprints() -> None:
    """Only provider-style lists fold; a different cause in parentheses is a different alert."""
    a = sam_actions.SamAlert(title="Task failed (db migration broken)", message="x", kind="", severity="error")
    b = sam_actions.SamAlert(title="Task failed (auth crash)", message="x", kind="", severity="error")
    c = sam_actions.SamAlert(title="Disk (/dev/sda", message="usage high on host A", kind="", severity="error")
    d = sam_actions.SamAlert(title="Disk (/dev/sdb", message="memory leak in service B", kind="", severity="error")
    assert a.fingerprint() != b.fingerprint()
    assert c.fingerprint() != d.fingerprint()


@pytest.mark.parametrize("line", [
    "hermes_server: task task_a1dfd4aca2b35f50 failed: RuntimeExecutionError: Runtime",
    "Error executing task task_a1dfd4aca2b35f50: Runtime 'internal_agent' execution error",
    "Task task_a1dfd4aca2b35f50 Execution timed out after 600s",
])
def test_an_agency_tasks_own_failure_is_not_a_fix_task(line: str) -> None:
    """2026-12-23: each failed fix task raised an alert that queued the next one."""
    alert = sam_actions.SamAlert(title=line, message=line, kind="error", severity="error")

    assert alert.is_task_outcome and not alert.fixable


def test_an_error_that_only_mentions_a_task_stays_fixable() -> None:
    for message in ("scheduler: task store failed: KeyError: 'owner_id'",
                    "Traceback in handler: hermes_server: task lookup crashed",
                    "TaskDispatcher: task task_a1dfd4aca2b35f50 crashed: KeyError"):
        alert = sam_actions.SamAlert(title=message, message=message, kind="error", severity="error")
        assert not alert.is_task_outcome and alert.fixable, message


def test_a_failed_task_line_queues_nothing(store, monkeypatch) -> None:
    line = "hermes_server: task task_a1dfd4aca2b35f50 failed: RuntimeExecutionError: Runtime"

    async def _feed(limit: int = 50) -> dict:
        return {"logs": [{"category": "error", "level": "error", "message": line}]}

    monkeypatch.setattr(server, "_get_activity_impl", _feed)
    asyncio.run(sam_actions.fix_alerts("system:ceo"))

    assert not store._mem
