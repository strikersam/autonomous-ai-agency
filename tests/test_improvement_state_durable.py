"""The improvement loop remembers its issues across a deploy.

Its state file is gitignored and Render wipes the disk on every deploy, so each
boot forgot what it had already filed and scheduled the same ``fix:`` jobs again
(about six per deploy, 2026-11). The state is now mirrored to the database.
"""
from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def setup_database_moks(monkeypatch):  # noqa: PT004 - no backend.server needed here
    pass


from agent import improvement_state_durable as durable  # noqa: E402
from agent.improvement_loop import (  # noqa: E402
    DetectedIssue,
    ImprovementLoop,
    IssueCategory,
    IssueSeverity,
)


class _FakeCollection:
    def __init__(self) -> None:
        self.docs: dict[str, dict] = {}

    async def find_one(self, query: dict) -> dict | None:
        return self.docs.get(query["key"])

    async def update_one(self, query: dict, update: dict, upsert: bool = False) -> None:
        self.docs[query["key"]] = dict(update["$set"])


@pytest.fixture
def server_loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(2)
    loop.close()


@pytest.fixture
def col(monkeypatch) -> _FakeCollection:
    fake = _FakeCollection()
    monkeypatch.setattr(durable, "_collection", lambda: fake)
    return fake


def _issue(n: int = 1) -> DetectedIssue:
    return DetectedIssue(
        issue_id=f"iss-{n}", category=IssueCategory.TEST_FAILURE, severity=IssueSeverity.HIGH,
        title=f"Failing test: tests/test_x.py::test_{n}", description="boom",
    )


def _wait_for(pred, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def _make(root: Path, loop, scheduled: list) -> ImprovementLoop:
    obj = ImprovementLoop(repo_root=root, on_task=lambda **kw: scheduled.append(kw["name"]))
    obj._main_loop = loop
    return obj


def test_a_fresh_container_does_not_refile_a_known_issue(tmp_path, server_loop, col) -> None:
    first: list = []
    before = _make(tmp_path / "boot1", server_loop, first)
    assert before.register_external_issue(_issue()) is True
    assert first == ["fix: Failing test: tests/test_x.py::test_1 [test_failure]"]
    assert _wait_for(lambda: col.docs.get("state")), "the state must reach the database"

    # The next deploy: a new disk with no state file, the same database.
    second: list = []
    after = _make(tmp_path / "boot2", server_loop, second)
    assert after.get_status()["active_issues"] == []
    after._hydrate()
    assert [i["title"] for i in after.get_status()["active_issues"]] == [_issue().title]
    assert after.register_external_issue(_issue()) is False
    assert second == [], "the same issue must not be scheduled again after a restart"


def test_hydration_never_reads_on_the_server_loop(tmp_path, server_loop, col) -> None:
    obj = _make(tmp_path, server_loop, [])
    col.docs["state"] = {"key": "state", "state": {"active_issues": [_issue().as_dict()]}}

    async def on_loop():
        obj._hydrate()
        return obj._hydrated

    hydrated = asyncio.run_coroutine_threadsafe(on_loop(), server_loop).result(2)
    assert hydrated is False, "skipped on the loop thread, left for the scan thread"
    obj._hydrate()
    assert obj._hydrated and len(obj.get_status()["active_issues"]) == 1


def test_without_a_server_loop_the_file_is_the_only_copy(tmp_path, col) -> None:
    obj = ImprovementLoop(repo_root=tmp_path, on_task=None)
    assert obj._main_loop is None
    obj.register_external_issue(_issue())
    assert col.docs == {}
    assert (tmp_path / ".claude" / "state" / "improvement-state.json").exists()


def test_an_unreachable_database_keeps_the_local_state(tmp_path, server_loop, monkeypatch) -> None:
    monkeypatch.setattr(durable, "_collection", lambda: None)
    obj = _make(tmp_path, server_loop, [])
    obj.register_external_issue(_issue())
    obj._hydrate()
    assert len(obj.get_status()["active_issues"]) == 1


def test_merge_unions_issues_and_honours_resolution() -> None:
    a, b, c = (_issue(n).as_dict() for n in (1, 2, 3))
    local = {"active_issues": [a, b], "resolved_issues": [], "scan_count": 2}
    remote = {"active_issues": [b, c], "resolved_issues": [{**a, "resolved": True}], "scan_count": 5}
    merged = durable.merge(local, remote)
    assert [i["issue_id"] for i in merged["active_issues"]] == ["iss-2", "iss-3"]
    assert [i["issue_id"] for i in merged["resolved_issues"]] == ["iss-1"]
    assert merged["scan_count"] == 5


def test_the_durable_copy_keeps_a_bounded_resolved_history() -> None:
    state = {"resolved_issues": [{"issue_id": str(n)} for n in range(500)]}
    snap = durable._snapshot(state)
    assert len(snap["resolved_issues"]) == durable._MAX_RESOLVED
    assert snap["resolved_issues"][-1]["issue_id"] == "499"


# ── Boot cost on a small instance (2026-11-27) ───────────────────────────────

def test_the_test_suite_scan_is_off_unless_enabled(tmp_path, monkeypatch) -> None:
    import agent.improvement_loop as il
    from packages.config import control_overrides

    calls: list = []
    monkeypatch.setattr(il.subprocess, "run", lambda *a, **k: calls.append(a) or None)
    obj = ImprovementLoop(repo_root=tmp_path, on_task=None)
    control_overrides.apply_overrides({"IMPROVEMENT_TEST_SCAN_ENABLED": "false"})
    try:
        assert obj._scan_test_failures() == []
        assert calls == [], "the serving container must not run pytest by default"
        control_overrides.apply_overrides({"IMPROVEMENT_TEST_SCAN_ENABLED": "true"})
        obj._scan_test_failures()
        assert calls, "an operator can switch the scan back on, live"
    finally:
        control_overrides.apply_overrides({})


def test_the_first_scan_waits_out_the_boot_rush(tmp_path, monkeypatch) -> None:
    import agent.improvement_loop as il

    monkeypatch.setattr(il, "BOOT_GRACE_SEC", 0.6)
    scans: list = []
    obj = ImprovementLoop(repo_root=tmp_path, on_task=None)
    monkeypatch.setattr(obj, "_scan_cycle", lambda: scans.append(time.monotonic()) or [])
    start = time.monotonic()
    obj.start()
    try:
        assert _wait_for(lambda: scans, timeout=3)
        assert scans[0] - start >= 0.5, "the first scan ran during the boot rush"
    finally:
        obj.stop()


def test_stopping_during_the_grace_period_skips_the_scan(tmp_path, monkeypatch) -> None:
    import agent.improvement_loop as il

    monkeypatch.setattr(il, "BOOT_GRACE_SEC", 30)
    scans: list = []
    obj = ImprovementLoop(repo_root=tmp_path, on_task=None)
    monkeypatch.setattr(obj, "_scan_cycle", lambda: scans.append(1) or [])
    obj.start()
    time.sleep(0.2)
    obj.stop()
    obj._thread.join(7)
    assert not obj._thread.is_alive() and scans == []


def test_the_sqlite_backend_can_hold_the_durable_copy(tmp_path) -> None:
    """Verifier note: the SQLite store refused the collection, so durability was silently off."""
    from packages.storage.sqlite import SQLiteStore

    store = SQLiteStore(str(tmp_path / "s.db"))
    col = getattr(store, durable.COLLECTION)

    async def roundtrip():
        await col.update_one({"key": durable.DOC_KEY},
                             {"$set": {"key": durable.DOC_KEY, "state": {"scan_count": 3}}}, upsert=True)
        return await col.find_one({"key": durable.DOC_KEY})

    doc = asyncio.run(roundtrip())
    assert doc and doc["state"]["scan_count"] == 3


def test_a_problem_that_came_back_after_it_was_resolved_stays_active():
    solved = {"issue_id": "ops-1", "title": "timeout", "detected_at": "2026-12-01T00:00:00Z"}
    back = {**solved, "detected_at": "2026-12-20T00:00:00Z"}
    after = {"active_issues": [back], "resolved_issues": [solved]}
    assert durable.merge(after, after)["active_issues"] == [back]
    assert durable.merge({"active_issues": [back]}, {"resolved_issues": [solved]})["active_issues"] == [back]
    assert durable.merge({"active_issues": [back]}, {"resolved_issues": [solved, back]})["active_issues"] == []
