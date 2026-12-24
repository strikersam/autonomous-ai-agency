"""A task survives outages, time limits and crashes, and continues where it stopped."""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agent.loop import AgentRunner
from agent.models import AgentPlan
from agent.run_resume import MAX_STALLS, RunResume, task_fingerprint
from packages.config import settings
from packages.runs import checkpoints
from runtimes.base import RuntimeExecutionError, TaskResult, TaskSpec
from runtimes.routing import RoutingDecision, RoutingPolicy, RuntimeRoutingPolicyEngine
from services.e2b_sandbox import SANDBOX_WORKDIR, E2BSandboxSession
from tasks import outage
from tasks import service as svc
from tasks.models import Task, TaskPriority, TaskStatus

DOWN = "All 1 brain provider attempt(s) failed: nvidia: nvidia HTTP 429"
PLAN = AgentPlan(goal="g", steps=[
    {"id": i, "description": f"write f{i}", "files": [f"f{i}.md"], "type": "create"} for i in (1, 2, 3)])


@pytest.fixture(autouse=True)
def _store():
    checkpoints.reset()
    yield
    checkpoints.reset()


def _git(root, *args):
    argv = ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args]
    subprocess.run(argv, cwd=root, check=True, capture_output=True)  # nosec - constant git argv, list form (no shell)


def _repo(path):
    path.mkdir()
    (path / "README.md").write_text("base\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "base"]):
        _git(path, *args)
    return path


class _Runner(AgentRunner):
    """The real loop with scripted planning, steps and judge."""

    def __init__(self, root, *, fail_at=None, judge=None, content="v1", slow=False):
        super().__init__(ollama_base="http://localhost:1", workspace_root=root)
        self.planned, self.ran, self.fail_at = 0, [], fail_at
        self.judge, self.content, self.slow = judge or {"verdict": "APPROVED"}, content, slow
        self.resume = RunResume("t1", task_fingerprint("title"), root)

    async def _generate_plan(self, *a, **kw):
        self.planned += 1
        return PLAN.model_copy(deep=True)

    async def _execute_step(self, goal, step, *a, **kw):
        self.ran.append(step["id"])
        base = {"step_id": step["id"], "description": step["description"], "observations": []}
        if step["id"] == self.fail_at:
            return {**base, "status": "failed", "issues": [DOWN], "outage": True, "changed_files": []}
        path = step["files"][0]
        self.tools.apply_diff(path, self.content)
        self._applied_content = {**self._applied_content, path: self.content}
        if self.slow:
            await asyncio.sleep(1.5)
        return {**base, "status": "applied", "changed_files": [path]}

    async def _chat_json(self, *a, **kw):
        if isinstance(self.judge, Exception):
            raise self.judge
        return self.judge

    async def go(self, budget=None):
        with patch("services.workflow_orchestrator.is_legacy_mode", return_value=True):
            return await self.run(instruction="x", history=[], requested_model=None,
                                  auto_commit=False, max_steps=30, time_budget_s=budget)


async def test_an_outage_stops_the_run_and_the_next_one_continues(tmp_path):
    first = _Runner(_repo(tmp_path / "a"), fail_at=2)
    result = await first.go()
    assert result["interrupted"] == "outage"
    assert first.ran == [1, 2], "steps after the outage must not burn more calls"

    second = _Runner(_repo(tmp_path / "b"))
    result = await second.go()
    assert (second.planned, second.ran) == (0, [2, 3])
    assert (tmp_path / "b" / "f1.md").read_text(encoding="utf-8") == "v1"
    assert [s["step_id"] for s in result["steps"]] == [1, 2, 3]
    assert "interrupted" not in result and result["judge"]["verdict"] == "APPROVED"

    third = _Runner(_repo(tmp_path / "c"))
    await third.go()
    assert third.planned == 1, "a judged run must not be resumed"


async def test_a_judge_outage_keeps_the_finished_work(tmp_path):
    first = _Runner(_repo(tmp_path / "a"), judge=RuntimeError(DOWN))
    assert (await first.go())["interrupted"] == "outage"
    second = _Runner(_repo(tmp_path / "b"))
    result = await second.go()
    assert second.ran == [] and result["judge"]["verdict"] == "APPROVED"


async def test_running_out_of_time_continues_later(tmp_path):
    first = _Runner(_repo(tmp_path / "a"), slow=True)
    result = await first.go(budget=3)
    assert result["interrupted"] == "time_budget" and first.ran == [1]
    second = _Runner(_repo(tmp_path / "b"))
    await second.go()
    assert second.ran == [2, 3]


async def test_a_file_changed_since_is_never_reverted(tmp_path):
    await _Runner(_repo(tmp_path / "a"), fail_at=2).go()
    root = _repo(tmp_path / "b")
    (root / "f1.md").write_text("someone else's\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "x")
    second = _Runner(root)
    await second.go()
    assert second.ran == [1, 2, 3]


async def test_a_changed_task_or_repeated_stalls_start_over(tmp_path):
    await _Runner(_repo(tmp_path / "a"), fail_at=2).go()
    other = _Runner(_repo(tmp_path / "b"))
    other.resume = RunResume("t1", task_fingerprint("other title"), tmp_path / "b")
    await other.go()
    assert other.planned == 1

    await _Runner(_repo(tmp_path / "c"), fail_at=2).go()
    root = _repo(tmp_path / "d")
    for _ in range(MAX_STALLS):  # crashed attempts: restored, then nothing more
        assert await RunResume("t1", task_fingerprint("title"), root).restore(_Runner(root), 30)
    assert await RunResume("t1", task_fingerprint("title"), root).restore(_Runner(root), 30) == []


async def test_credentials_are_never_saved(tmp_path):
    secret = "password: 'hunter2hunter2'\nAKIAIOSFODNN7EXAMPLE ghp_" + "a" * 36
    await _Runner(_repo(tmp_path / "a"), fail_at=2, content=secret).go()
    assert "ghp_" not in str(await checkpoints.load_latest("task-resume-t1"))


def _task() -> Task:
    return Task(title="t", owner_id="u", status=TaskStatus.IN_PROGRESS)


def _coordinator():
    c = svc.TaskExecutionCoordinator.__new__(svc.TaskExecutionCoordinator)
    c.workflow = SimpleNamespace(
        transition=lambda task, status, **kw: setattr(task, "status", status),
        add_comment=lambda *a, **kw: None)
    return c


def test_an_outage_never_uses_up_the_task(monkeypatch):
    c, t = _coordinator(), _task()
    for _ in range(20):
        c._requeue_or_block_unavailable(t, RuntimeError(DOWN), what="No runtime available")
        assert t.status == TaskStatus.TODO and t.pending_agent_run
    assert t.retry_not_before - time.time() <= 1800
    first = next(e for e in t.execution_log if e.event_type == outage.EVENT)
    first.timestamp = time.time() - (settings.task_outage_wait_hours + 1) * 3600
    # The window is spent: the very next call parks the task instead of handing it
    # _DISPATCH_RETRY_LIMIT more deferrals on a runtime that is still down.
    c._requeue_or_block_unavailable(t, RuntimeError(DOWN), what="No runtime available")
    assert t.status == TaskStatus.BLOCKED and not t.pending_agent_run


def test_a_task_fault_still_blocks_after_five():
    c, t = _coordinator(), _task()
    for _ in range(svc._DISPATCH_RETRY_LIMIT + 1):
        c._requeue_or_block_unavailable(t, RuntimeError("sandbox broke"), what="x")
    assert t.status == TaskStatus.BLOCKED


async def test_a_run_out_of_time_is_requeued_at_once():
    c, t = _coordinator(), _task()
    raw = {"plan": {"steps": [{}, {}]}, "steps": [{"status": "applied"}]}
    result = TaskResult(runtime_id="hermes", task_id=t.task_id, success=False, output="1/1 steps",
                        metadata={"interrupted": "time_budget", "raw_result": raw})
    await c._apply_result(t, None, result)
    assert t.status == TaskStatus.TODO and t.pending_agent_run and t.retry_not_before is None
    assert "1 of 2" in t.execution_log[-1].message


def test_the_runtime_gets_the_tasks_time_limit():
    c = _coordinator()
    c.execution_timeout_s, c.workspace_root = 3600.0, "."
    spec = c._build_spec(_task(), None, may_ship=False)
    assert spec.timeout_sec == 3600 and spec.context["resume"]["key"]


def _engine(primary, others):
    adapters = {a.RUNTIME_ID: a for a in [primary, *others]}
    return RuntimeRoutingPolicyEngine(
        SimpleNamespace(get=adapters.get), SimpleNamespace(is_available=lambda _id: True),
        RoutingPolicy(fallback_runtime_ids=["internal_agent", "hermes"]))


def _adapter(rid, outcome):
    execute = AsyncMock(side_effect=outcome) if isinstance(outcome, Exception) else AsyncMock(
        return_value=TaskResult(runtime_id=rid, task_id="t", success=outcome, output=rid))
    return SimpleNamespace(RUNTIME_ID=rid, execute=execute, display_name=rid,
                           readiness_check=AsyncMock(return_value=SimpleNamespace(ready=True)))


@pytest.mark.parametrize("primary,outcome,expected", [
    ("internal_agent", RuntimeExecutionError("internal_agent", "crash"), "hermes"),
    ("hermes", RuntimeExecutionError("hermes", "crash"), "internal_agent"),
    ("goose", False, "internal_agent"),
    ("hermes", False, "hermes"),
])
async def test_another_agent_takes_over(primary, outcome, expected):
    first = _adapter(primary, outcome)
    others = [_adapter(r, True) for r in ("internal_agent", "hermes") if r != primary]
    decision = RoutingDecision(task_id="t", task_type="general", selected_runtime_id=primary,
                               model_used=None, provider_used=None, reason="")
    with patch("runtimes.routing._governance_check", return_value=None):
        result = await _engine(first, others)._execute_with_fallback(
            TaskSpec(task_id="t", instruction="x"), first, decision)
    assert result.runtime_id == expected


async def test_hermes_returns_the_verdict_and_never_the_token(monkeypatch):
    from services import hermes_server as hs

    monkeypatch.setenv("HERMES_API_KEY", "k")
    meta = {"github_token": "ghp_x", "raw_result": {"judge": {"verdict": "APPROVED"}},
            "agent_comment": "report", "interrupted": None}
    done = TaskResult(runtime_id="internal_agent", task_id="t", success=True, output="o", metadata=meta)
    execute = "runtimes.adapters.internal_agent.InternalAgentAdapter.execute"
    with patch(execute, AsyncMock(return_value=done)):
        body = await hs.run_task(hs.TaskIn(instruction="x"), authorization="Bearer k")
    assert body["metadata"] == {"raw_result": meta["raw_result"], "agent_comment": "report"}
    assert "crashed" not in body

    async def never(self, spec):
        await asyncio.sleep(60)

    with patch(execute, never):
        body = await hs.run_task(hs.TaskIn(instruction="x", timeout_sec=1), authorization="Bearer k")
    assert body["crashed"] and "TimeoutError" in body["output"]


async def test_capped_blocked_tasks_do_not_hide_one_that_can_run(monkeypatch):
    from tasks import dispatcher as dsp

    capped = [_task() for _ in range(3)]
    for t in capped:
        t.auto_retry_count = dsp._AUTO_RETRY_MAX
    ready = _task()
    for t in [*capped, ready]:
        t.status, t.updated_at = TaskStatus.BLOCKED, 1.0
    queue = [*capped, ready]
    retried = []
    d = dsp.TaskDispatcher.__new__(dsp.TaskDispatcher)
    d.max_concurrency = 2
    d.store = SimpleNamespace(update=AsyncMock(),
                              list_blocked=AsyncMock(side_effect=lambda limit: queue[:limit]))
    d.coordinator = SimpleNamespace(workflow=SimpleNamespace(
        retry=lambda task, **kw: retried.append(task.task_id)))
    await d._auto_retry_blocked()
    assert retried == [ready.task_id]


@pytest.mark.parametrize("role,scope", [("admin", None), ("user", "u1")])
async def test_doctor_counts_the_companies_the_company_page_shows(role, scope):
    """The platform's own company belongs to the bootstrap account, not to the admin."""
    from backend import server

    seen = AsyncMock(return_value=[])
    counted = AsyncMock(return_value=11)
    store = SimpleNamespace(list_companies=seen, count_companies=counted)
    with patch.object(server, "get_company_graph_store", return_value=store):
        checks = await server.get_doctor_diagnostics(
            user={"_id": "u1", "id": "u1", "role": role, "email": "a@b.c"})
    assert seen.await_args.kwargs["owner_id"] == scope
    graph = next(c for c in checks.checks if c.id == "company_graph")
    # An admin's page is capped at 10; the diagnostic must not stop there.
    assert graph.detail == ("11 company(s) onboarded" if role == "admin" else "No companies onboarded yet")


async def test_a_failed_restore_takes_back_only_what_it_wrote(tmp_path, monkeypatch):
    await _Runner(_repo(tmp_path / "a"), fail_at=2).go()
    root = _repo(tmp_path / "b")
    (root / "README.md").write_text("uncommitted work\n", encoding="utf-8")
    runner = _Runner(root)
    monkeypatch.setattr(RunResume, "_save", AsyncMock(side_effect=[RuntimeError("x"), True, True, True, True]))
    assert await runner.resume.restore(runner, 30) == []
    assert not (root / "f1.md").exists()
    assert (root / "README.md").read_text(encoding="utf-8") == "uncommitted work\n"


def test_a_rollback_snapshot_is_never_truncated(tmp_path):
    """A rollback writes the file back verbatim, so its snapshot must be whole.

    ``runner._safe_read()`` stops at 200 000 characters; restoring that prefix
    left a truncated file for the next execution step.
    """
    root = _repo(tmp_path / "big")
    body = "x" * 250_000
    (root / "big.txt").write_text(body, encoding="utf-8")
    resume = RunResume("t1", "fp", root)
    assert len(resume._snapshot("big.txt")) == 250_000
    assert resume._snapshot("missing.txt") is None


async def test_a_rejected_restore_removes_the_file_from_the_sandbox_too(tmp_path):
    """A file the attempt created is deleted everywhere, not left empty in the sandbox."""
    root = _repo(tmp_path / "sb")
    (root / "new.md").write_text("", encoding="utf-8")
    resume = RunResume("t1", "fp", root)
    calls: list[tuple[str, dict]] = []

    async def _call_tool(name, args):
        calls.append((name, args))
        return '{"exit_code": 0}'

    runner = SimpleNamespace(_mcp=SimpleNamespace(call_tool=_call_tool),
                             tools=SimpleNamespace(apply_diff=lambda *a: None))
    await resume._put_back(runner, {"new.md": None})
    assert calls and calls[0][0] == "run_command" and "rm -f" in calls[0][1]["cmd"]
    assert not (root / "new.md").exists()


def test_a_client_cannot_name_another_tasks_checkpoint():
    """``resume`` is the coordinator's key; composer context must not carry it (CWE-862)."""
    from backend import server

    assert server._client_agent_context({"resume": {"key": "other-task"}, "repo": "x"}) == {"repo": "x"}
    assert server._client_agent_context(None) is None


async def test_a_failed_sandbox_delete_is_not_ignored(tmp_path):
    resume = RunResume("t1", "fp", _repo(tmp_path / "sb"))
    runner = SimpleNamespace(_mcp=SimpleNamespace(call_tool=AsyncMock(return_value='{"exit_code": 1}')),
                             tools=SimpleNamespace(apply_diff=lambda *a: None))
    with pytest.raises(RuntimeError):
        await resume._put_back(runner, {"new.md": None})


def test_an_unreadable_file_is_not_taken_for_a_missing_one(tmp_path):
    """``None`` makes a rollback delete the file."""
    root = _repo(tmp_path / "r")
    (root / "logo.bin").write_bytes(b"\xff\xfe\x00")
    with pytest.raises(UnicodeDecodeError):
        RunResume("t1", "fp", root)._snapshot("logo.bin")


async def test_a_rollback_keeps_the_line_endings(tmp_path):
    root = _repo(tmp_path / "r")
    (root / "dos.txt").write_bytes(b"a\r\nb\r\n")
    resume, runner = RunResume("t1", "fp", root), _Runner(root)
    before = {"dos.txt": resume._snapshot("dos.txt")}
    (root / "dos.txt").write_text("changed", encoding="utf-8")
    await resume._put_back(runner, before)
    assert (root / "dos.txt").read_bytes() == b"a\r\nb\r\n"


def test_saved_edits_are_bound_to_their_repository_and_branch(tmp_path):
    def fingerprint(**target):
        context = {"resume": {"key": "t1", "fingerprint": "fp"}, **target}
        return RunResume.from_context(context, tmp_path).fingerprint

    one = fingerprint(repo_url="https://x/a", base_branch="main")
    assert one == fingerprint(repo_url="https://x/a", base_branch="main")
    assert one != fingerprint(repo_url="https://x/b", base_branch="main")
    assert one != fingerprint(repo_url="https://x/a", base_branch="dev")


async def test_the_direct_run_endpoint_drops_a_client_resume_key(monkeypatch):
    from runtimes import api

    adapter = SimpleNamespace(readiness_check=AsyncMock(return_value=SimpleNamespace(ready=True)),
                              execute=AsyncMock(return_value=SimpleNamespace(as_dict=dict)))
    monkeypatch.setattr(api, "get_runtime_manager",
                        lambda: SimpleNamespace(_registry=SimpleNamespace(get=lambda _id: adapter)))
    body = api.RunTaskBody(instruction="x", context={"resume": {"key": "other-task"}, "repo": "x"})
    await api.run_task_on_runtime("hermes", body, user={})
    assert adapter.execute.await_args.args[0].context == {"repo": "x"}


async def test_progress_that_cannot_be_restored_is_kept_then_dropped(tmp_path, monkeypatch):
    """A failed undo ends the run without erasing the save, and cannot repeat for ever."""
    await _Runner(_repo(tmp_path / "a"), fail_at=2).go()
    for attempt in range(MAX_STALLS):
        runner = _Runner(_repo(tmp_path / f"b{attempt}"))
        monkeypatch.setattr(runner.resume, "_restore_step", AsyncMock(side_effect=OSError("disk")))
        monkeypatch.setattr(runner.resume, "_put_back", AsyncMock(side_effect=OSError("disk")))
        with pytest.raises(RuntimeError):
            await runner.resume.restore(runner, 30)
    last = _Runner(_repo(tmp_path / "c"))
    assert await last.resume.restore(last, 30) == [] and last.resume.plan is None


async def test_saved_edits_do_not_move_to_another_checkout(tmp_path):
    """Same request, but the clone failed and the run fell back to a different repository."""
    first = _repo(tmp_path / "a")
    _git(first, "remote", "add", "origin", "https://user:old@host/one.git")
    await _Runner(first, fail_at=2).go()
    for name, url, kept in (("b", "https://host/other.git", 0), ("c", "https://user:new@host/one.git", 1)):
        root = _repo(tmp_path / name)
        _git(root, "remote", "add", "origin", url)
        runner = _Runner(root)
        assert len(await runner.resume.restore(runner, 30)) == kept


async def test_a_later_edit_by_a_tool_is_what_gets_restored(tmp_path):
    """The save took the loop's own write and missed an ``edit_file`` made after it."""
    class Edits(_Runner):
        async def _execute_step(self, goal, step, *a, **kw):
            result = await super()._execute_step(goal, step, *a, **kw)
            if step["id"] == 1:
                (self.resume.root / "f1.md").write_text("edited later", encoding="utf-8")
            return result

    await Edits(_repo(tmp_path / "a"), fail_at=2).go()
    await _Runner(_repo(tmp_path / "b")).go()
    assert (tmp_path / "b" / "f1.md").read_text(encoding="utf-8") == "edited later"


async def test_a_plan_with_repeated_step_ids_is_never_resumed(tmp_path):
    class Repeated(_Runner):
        async def _generate_plan(self, *a, **kw):
            plan = await super()._generate_plan(*a, **kw)
            plan.steps[1].id = 1
            return plan

    await Repeated(_repo(tmp_path / "a"), fail_at=3).go()
    second = Repeated(_repo(tmp_path / "b"))
    await second.go()
    assert second.ran == [1, 1, 3], "every planned step runs"


async def test_test_output_that_quotes_an_outage_is_no_outage(tmp_path):
    class Quotes(_Runner):
        async def _execute_step(self, goal, step, *a, **kw):
            return {**await super()._execute_step(goal, step, *a, **kw), "status": "failed", "issues": [f"E {DOWN}"]}

    result = await Quotes(_repo(tmp_path / "a")).go()
    assert "interrupted" not in result
    assert not outage.result_is_outage(f"report: {DOWN}", {"raw_result": result})
    assert outage.result_is_outage(DOWN, {})


async def test_an_outage_raised_inside_a_step_is_no_stall(tmp_path):
    class Raises(_Runner):
        async def _execute_step(self, goal, step, *a, **kw):
            if step["id"] == 2:
                raise RuntimeError(DOWN)
            return await super()._execute_step(goal, step, *a, **kw)

    for attempt in range(MAX_STALLS + 2):
        assert (await Raises(_repo(tmp_path / f"a{attempt}")).go())["interrupted"] == "outage"
    last = _Runner(_repo(tmp_path / "z"))
    await last.go()
    assert last.ran == [2, 3]


async def test_an_old_outage_does_not_shorten_the_wait_of_a_new_one():
    c, t = _coordinator(), _task()
    c._requeue_or_block_unavailable(t, RuntimeError(DOWN), what="x")
    t.execution_log[-1].timestamp = time.time() - (settings.task_outage_wait_hours + 1) * 3600
    failed = TaskResult(runtime_id="hermes", task_id=t.task_id, success=False, output="tests failed",
                        metadata={"raw_result": {"steps": [{"status": "failed", "issues": ["x"]}]}})
    c._maybe_retry = lambda *a, **kw: False
    await c._apply_result(t, None, failed)
    t.status = TaskStatus.IN_PROGRESS
    c._requeue_or_block_unavailable(t, RuntimeError(DOWN), what="x")
    assert t.status == TaskStatus.TODO and t.pending_agent_run


async def test_a_command_line_agent_leaves_time_for_the_next_one():
    first, second = _adapter("goose", RuntimeExecutionError("goose", "Timeout")), _adapter("internal_agent", True)
    decision = RoutingDecision(task_id="t", task_type="general", selected_runtime_id="goose",
                               model_used=None, provider_used=None, reason="")
    spec = TaskSpec(task_id="t", instruction="x", timeout_sec=3600, context={"time_budget_deadline": 1.0})
    with patch("runtimes.routing._governance_check", return_value=None):
        result = await _engine(first, [second])._execute_with_fallback(spec, first, decision)
    assert result.runtime_id == "internal_agent"
    assert first.execute.await_args.args[0].timeout_sec == 1800


def test_a_hermes_reply_can_always_be_encoded():
    import json

    from services.hermes_server import _returned_metadata

    loop: dict = {"text": "\ud800", "raw": b"\xff", ("a", 1): {1, 2}, "nan": float("nan"), "exc": ValueError("x")}
    loop["self"] = loop
    json.dumps(_returned_metadata({"raw_result": loop}), allow_nan=False, ensure_ascii=False).encode("utf-8")


async def test_a_newer_sandbox_is_never_overwritten(tmp_path):
    await _Runner(_repo(tmp_path / "a"), fail_at=2).go()
    runner = _Runner(_repo(tmp_path / "b"))
    call = AsyncMock(return_value='{"exit_code": 0, "stdout": "0123abc\\n"}')
    runner._mcp = SimpleNamespace(call_tool=call)
    assert await runner.resume.restore(runner, 30) == []
    assert [c.args[0] for c in call.await_args_list] == ["run_command"]


def test_digests_survive_redaction_for_a_path_named_token(tmp_path):
    from agent.run_resume import _keep_fingerprints
    from packages.runs.redaction import redact_value

    result = {"file_fingerprints": {"auth/token": "abc"}, "check_results": [{"fingerprints": {"auth/token": "abc"}}]}
    assert _keep_fingerprints(result, redact_value(result)) == result


async def test_a_hermes_crash_is_raised_so_another_agent_can_take_over(monkeypatch):
    import httpx

    from runtimes.adapters.hermes import HermesAdapter

    reply = httpx.Response(200, json={"task_id": "t", "status": "failed", "crashed": True, "output": "boom"})
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(return_value=reply))
    with pytest.raises(RuntimeExecutionError, match="boom"):
        await HermesAdapter().execute(TaskSpec(task_id="t", instruction="x"))


def test_both_built_in_agents_are_fallbacks():
    from runtimes.manager import get_runtime_manager

    assert {"internal_agent", "hermes"} <= set(get_runtime_manager()._router._policy.fallback_runtime_ids)


async def test_nothing_is_restored_when_the_attempt_cannot_be_counted(tmp_path, monkeypatch):
    """Storage that can be read but not written would defeat the MAX_STALLS limit."""
    await _Runner(_repo(tmp_path / "a"), fail_at=2).go()
    monkeypatch.setattr(checkpoints, "save", AsyncMock(return_value=False))
    root = _repo(tmp_path / "b")
    runner = _Runner(root)
    assert await runner.resume.restore(runner, 30) == [] and runner.resume.plan is None
    assert not (root / "f1.md").exists()


# ── sandboxes, shell edits and the queue ─────────────────────────────────────

def _bash() -> str | None:
    found = shutil.which("bash")
    if found and "system32" not in found.lower() and "windowsapps" not in found.lower():
        return found
    git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
    return str(git_bash) if git_bash.exists() else None


class _LocalBox:
    """An E2B sandbox played by a local folder and a real shell."""

    def __init__(self, box):
        self.box, self.commands, self.files = box, self, SimpleNamespace(write=self.write, read=self.read)

    def _local(self, text):
        box = self.box.as_posix()
        return text.replace("/tmp/", f"{box}-").replace(SANDBOX_WORKDIR, box).replace("C:/", "/c/")  # nosec B108

    def _path(self, path):
        return Path(self._local(str(path).replace("\\", "/")).replace("/c/", "C:/"))

    async def run(self, cmd, timeout=0):
        done = subprocess.run([_bash(), "-c", self._local(cmd)], capture_output=True, text=True)  # nosec - test shell
        return SimpleNamespace(exit_code=done.returncode, stdout=done.stdout, stderr=done.stderr)

    async def write(self, path, content):
        target = self._path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content if isinstance(content, bytes) else content.encode())

    async def read(self, path, **_):
        return self._path(path).read_bytes().decode()

    async def set_timeout(self, *_):
        return None


async def _seeded(box, host):
    """A session filled by the real ``seed_from_worktree``."""
    box.mkdir()
    session = E2BSandboxSession.__new__(E2BSandboxSession)
    vars(session).update(_configs=[], _config=SimpleNamespace(timeout_sec=600, provider="e2b"), _closed=False,
                         _sandbox=_LocalBox(box), _leak_watch=None, _last_keepalive=time.time() + 1e9,
                         _preview_hosts={}, _seeded=False, _base_sha=None)
    assert await session.seed_from_worktree(str(host))
    return session


class _ShellRunner(_Runner):
    """Step 2 edits step 1's file, adds one and deletes one with a command, and reports none of it."""

    async def _execute_step(self, goal, step, *a, **kw):
        result = await super()._execute_step(goal, step, *a, **kw)
        if step["id"] == 2 and result["status"] == "applied":
            cmd = "echo ADDED >> f1.md; echo n > extra.md; rm README.md"
            if self._mcp is not None:
                await self._mcp.call_tool("run_command", {"cmd": cmd})
            else:
                subprocess.run([_bash(), "-c", cmd], cwd=self.tools.root, check=True)  # nosec - test shell
        return result


@pytest.mark.skipif(_bash() is None, reason="needs a POSIX shell")
@pytest.mark.parametrize("sandbox", [False, True])
async def test_what_a_command_did_survives_a_resume(tmp_path, sandbox):
    """With a sandbox this also proves that one filled from the host resumes at all."""
    async def attempt(name, fail_at):
        root = _repo(tmp_path / name)
        runner = _ShellRunner(root, fail_at=fail_at)
        work = root
        if sandbox:
            work = tmp_path / f"{name}-box"
            runner._mcp = await _seeded(work, root)
            runner.tools.apply_diff = lambda path, text: (work / path).write_text(text, encoding="utf-8")
        await runner.go()
        return runner, work

    await attempt("a", 3)
    second, work = await attempt("b", None)
    assert second.planned == 0 and second.ran == [3]
    assert (work / "f1.md").read_text(encoding="utf-8").strip() == "v1ADDED"
    assert (work / "extra.md").read_text(encoding="utf-8").split() == ["n"]
    assert not (work / "README.md").exists()


async def test_a_restored_file_keeps_its_bytes(tmp_path):
    root = _repo(tmp_path / "r")
    resume, runner = RunResume("t1", "fp", root), _Runner(root)
    await resume._write(runner, "dos.bat", "a\r\nb\r\n")
    assert (root / "dos.bat").read_bytes() == b"a\r\nb\r\n"
    with pytest.raises(ValueError):
        await resume._write(runner, "../outside.txt", "x")
    (tmp_path / "keep.txt").write_text("mine", encoding="utf-8")
    with pytest.raises(ValueError):
        await resume._write(runner, "../keep.txt", None)
    assert (tmp_path / "keep.txt").exists()


async def test_an_outage_on_the_last_tool_call_of_a_step_is_an_outage(tmp_path, monkeypatch):
    monkeypatch.setattr("agent.loop._max_explore_calls", lambda: 1)
    runner = AgentRunner(ollama_base="http://localhost:1", workspace_root=_repo(tmp_path / "r"))
    monkeypatch.setattr(runner, "_chat_json", AsyncMock(side_effect=RuntimeError(DOWN)))
    result = await runner._execute_step(
        goal="g", step={"id": 1, "description": "d", "files": ["f.md"], "type": "create"}, requested_model=None)
    assert result["status"] == "failed" and result["outage"] is True


async def test_a_gated_tool_edit_is_what_later_checks_see(tmp_path, monkeypatch):
    root = _repo(tmp_path / "r")
    runner = AgentRunner(ollama_base="http://localhost:1", workspace_root=root)
    replies = iter([{"tool": "edit_file", "args": {"path": "README.md", "old_string": "base", "new_string": "new"}},
                    {"status": "pass", "issues": [], "confidence": 0.9}, {"tool": "finish", "args": {"reason": "x"}}])
    monkeypatch.setattr(runner, "_chat_json", AsyncMock(side_effect=lambda *a, **k: next(replies)))
    runner._applied_content = {"README.md": "stale"}
    await runner._execute_step(
        goal="g", step={"id": 1, "description": "d", "files": [], "type": "analyze"}, requested_model=None)
    assert runner._applied_content["README.md"].split() == ["new"]


async def test_a_saved_step_keeps_its_digests(tmp_path):
    root = _repo(tmp_path / "r")
    runner = _Runner(root)
    await runner.resume.restore(runner, 30)
    await runner.resume.planned(PLAN.model_copy(deep=True), runner)
    (root / "f1.md").write_text("v1", encoding="utf-8")
    prints = {"auth/token": "abc"}
    await runner.resume.record(runner, {"step_id": 1, "status": "applied", "changed_files": ["f1.md"],
                                        "file_fingerprints": prints})
    assert runner.resume.steps[0]["result"]["file_fingerprints"] == prints


async def test_the_internal_agent_hands_the_resume_key_to_the_loop(tmp_path, monkeypatch):
    from runtimes.adapters import internal_agent

    seen = []

    async def _run(self, *a, **kw):
        seen.append(self.resume)
        return {"steps": [], "report": "r" * 100, "judge": {}}

    monkeypatch.setattr(internal_agent.AgentRunner, "run", _run)
    adapter = internal_agent.InternalAgentAdapter({"workspace_root": str(tmp_path)})
    await adapter.execute(TaskSpec(task_id="t", instruction="x", workspace_path=str(tmp_path),
                                   context={"resume": {"key": "t9", "fingerprint": "fp"}}))
    assert seen and seen[0].key == "task-resume-t9"


def test_a_run_that_never_gets_further_is_not_continued_for_ever():
    task = Task(owner_id="o", title="t")
    assert [outage.continue_later(task, 2, 5) for _ in range(4)] == [True, True, True, False]
    moving = Task(owner_id="o", title="t")
    assert all(outage.continue_later(moving, done, 9) for done in range(6))
    # Starting over once (its files changed on the base branch) is not standing still.
    restarted = Task(owner_id="o", title="t")
    assert all(outage.continue_later(restarted, done, 9) for done in (4, 5, 6, 1, 3, 7))
    several = Task(owner_id="o", title="t")
    assert all(outage.continue_later(several, done, 9) for done in (5, 1, 6, 2, 7, 3, 8))


async def test_a_half_finished_task_goes_before_new_ones_of_its_priority():
    from tasks.store import TaskStore

    store = TaskStore()
    new, half, urgent = (Task(owner_id="o", title=title, pending_agent_run=True) for title in ("new", "half", "urgent"))
    urgent.priority = TaskPriority.URGENT
    outage.continue_later(half, 1, 3)
    for task in (new, half, urgent):
        await store.create(task)
    assert [t.title for t in await store.list_pending(limit=3)] == ["urgent", "half", "new"]


async def test_a_step_that_changed_a_protected_file_is_done_again_instead_of_failing(tmp_path):
    """Changing an existing ``.env`` back is refused by the file tools: every attempt failed."""
    class Env(_Runner):
        async def _execute_step(self, goal, step, *a, **kw):
            result = await super()._execute_step(goal, step, *a, **kw)
            if step["id"] == 2:
                (self.resume.root / ".env").write_text("NAME=changed\n", encoding="utf-8")
            return result

    def repo(name):
        root = _repo(tmp_path / name)
        (root / ".env").write_text("NAME=value\n", encoding="utf-8")
        _git(root, "add", "-f", ".env")
        _git(root, "commit", "-qm", "env")
        return root

    await Env(repo("a"), fail_at=3).go()
    again = _Runner(repo("b"))
    assert [saved["step_id"] for saved in await again.resume.restore(again, 30)] == [1]
    assert (tmp_path / "b" / ".env").read_text(encoding="utf-8") == "NAME=value\n"


async def test_a_new_file_with_a_protected_name_is_still_restored(tmp_path):
    class Token(_Runner):
        async def _execute_step(self, goal, step, *a, **kw):
            result = await super()._execute_step(goal, step, *a, **kw)
            if step["id"] == 2:
                (self.resume.root / "cache.db").write_text("made by a test run", encoding="utf-8")
            return result

    await Token(_repo(tmp_path / "a"), fail_at=3).go()
    again = _Runner(_repo(tmp_path / "b"))
    assert len(await again.resume.restore(again, 30)) == 2


async def test_a_link_out_of_the_workspace_is_never_saved(tmp_path):
    root = _repo(tmp_path / "r")
    (tmp_path / "secret.txt").write_text("outside", encoding="utf-8")
    try:
        (root / "link.txt").symlink_to(tmp_path / "secret.txt")
    except OSError:
        pytest.skip("this account may not create symlinks")
    with pytest.raises(ValueError):
        RunResume("t1", "fp", root)._snapshot("link.txt")


@pytest.mark.parametrize("raw,expected", [
    (":000000 100644 0 1 A\tnew.md\n:100755 100755 1 2 M\trun.sh\n:100644 000000 1 0 D\told.md\n",
     {"new.md": "A", "run.sh": "M", "old.md": "D"}),
    (":000000 120000 0 1 A\tlink\n", None),
    (":000000 160000 0 1 A\tmodule\n", None),
    (":120000 000000 1 0 D\tlink\n", None),
    (":120000 100644 1 2 T\tlink\n", None),
    (":100644 100755 1 1 M\trun.sh\n", None),
    (":100755 100644 1 1 M\trun.sh\n", None),
    (":100755 000000 1 0 D\trun.sh\n", None),
    (':000000 100644 0 1 A\t"odd\\tname"\n', None),
    (":000000 100644 0 1 A\tpkg/__pycache__/x.pyc\n", {}),
    (":100644 100644 0 1 M\tdocs/.tox/kept.md\n", {"docs/.tox/kept.md": "M"}),
])
async def test_only_plain_text_files_are_saved(tmp_path, raw, expected):
    resume = RunResume("t1", "fp", tmp_path)
    resume._tree, resume._working_tree = "a", AsyncMock(return_value="b")
    resume._base_paths = frozenset({"docs/.tox/kept.md"})
    resume._git_in = AsyncMock(return_value=raw)
    assert await resume._changes(None) == expected


async def test_edits_of_a_sandbox_with_another_checkout_are_not_saved(tmp_path):
    """Host clone failed, sandbox clone worked: a later attempt on the host must not get them."""
    first = _Runner(_repo(tmp_path / "a"), fail_at=2)
    first._mcp = SimpleNamespace(call_tool=AsyncMock(return_value='{"exit_code": 0, "stdout": "0123abc|9|x"}'))
    await first.resume.restore(first, 30)
    await first.resume.planned(PLAN.model_copy(deep=True), first)
    assert await checkpoints.load_latest(first.resume.key) == []


def test_a_deferral_does_not_end_a_continuation():
    task = Task(owner_id="o", title="t")
    outage.continue_later(task, 1, 3)
    for _ in range(4):
        task.add_log("no brain", event_type="brain_unavailable")
    assert outage.is_continuation(task.model_dump())
    task.add_log("started", event_type="execution_context")
    assert not outage.is_continuation(task.model_dump())


async def test_an_agent_that_timed_out_is_stopped_before_the_next_one_starts(tmp_path):
    import sys

    from runtimes.adapters.goose import GooseAdapter
    from runtimes.tracking import spawn_process

    procs = []

    class _Hangs(GooseAdapter):
        async def execute(self, spec):
            procs.append(await spawn_process(sys.executable, "-c", "import time; time.sleep(60)"))
            self.track_process(spec.task_id, procs[0])
            raise RuntimeExecutionError(self.RUNTIME_ID, "Timeout after 1s", spec.task_id)

    with pytest.raises(RuntimeExecutionError):
        await _Hangs({}).execute(TaskSpec(task_id="t", instruction="x", workspace_path=str(tmp_path)))
    assert procs[0].returncode is not None


async def _tracking(root):
    runner = _Runner(root)
    await runner.resume.restore(runner, 30)
    await runner.resume.planned(PLAN.model_copy(deep=True), runner)
    return runner


async def test_a_tracked_file_that_gitignore_names_is_compared_too(tmp_path):
    root = _repo(tmp_path / "r")
    (root / "gen.md").write_text("old\n", encoding="utf-8")
    (root / ".gitignore").write_text("gen.md\n", encoding="utf-8")
    _git(root, "add", "-f", ".")
    _git(root, "commit", "-qm", "tracked and ignored")
    runner = await _tracking(root)
    (root / "gen.md").write_bytes(b"new\n")
    await runner.resume.record(runner, {"step_id": 1, "status": "applied", "changed_files": []})
    assert runner.resume.steps[0]["files"]["gen.md"]["content"] == "new\n"


async def test_a_coverage_file_left_by_a_check_does_not_stop_saving(tmp_path):
    root = _repo(tmp_path / "r")
    runner = await _tracking(root)
    for name in (".coverage", ".coverage.host.1"):
        (root / name).write_bytes(b"SQLite\x00\xff")
    await runner.resume.record(runner, {"step_id": 1, "status": "applied", "changed_files": []})
    assert [step["files"] for step in runner.resume.steps] == [{}]


@pytest.mark.parametrize("content", ["\ufffdPNG", "SQLite\0"])
async def test_a_binary_file_is_never_saved_as_text(tmp_path, monkeypatch, content):
    """A sandbox returns undecodable bytes as U+FFFD; putting that back would corrupt the file."""
    root = _repo(tmp_path / "r")
    runner = await _tracking(root)
    (root / "logo.png").write_bytes(b"\x89PNG")
    monkeypatch.setattr(runner.resume, "_current", AsyncMock(return_value=content))
    await runner.resume.record(runner, {"step_id": 1, "status": "applied", "changed_files": []})
    assert runner.resume.steps == []


@pytest.mark.skipif(_bash() is None, reason="needs a POSIX shell")
async def test_the_seed_commit_holds_a_tracked_file_that_gitignore_names(tmp_path):
    root = _repo(tmp_path / "r")
    (root / "gen.md").write_bytes(b"old\n")
    (root / ".gitignore").write_bytes(b"gen.md\n")
    _git(root, "add", "-f", ".")
    _git(root, "commit", "-qm", "tracked and ignored")
    runner = _Runner(root)
    runner._mcp = await _seeded(tmp_path / "box", root)
    await runner.resume.restore(runner, 30)
    await runner.resume.planned(PLAN.model_copy(deep=True), runner)
    (tmp_path / "box" / "gen.md").write_bytes(b"new\n")
    assert await runner.resume._changes(runner) == {"gen.md": "M"}


async def test_a_file_withheld_from_the_sandbox_is_never_sent_to_it(tmp_path):
    """A rollback writes the host's version to the sandbox, so such a step is not saved or restored."""
    root = _repo(tmp_path / "r")
    runner = await _tracking(root)
    runner.resume._changes = AsyncMock(return_value={"README.md": "A"})  # the host has it, the seed did not
    await runner.resume.record(runner, {"step_id": 1, "status": "applied", "changed_files": []})
    assert runner.resume.steps == []

    (root / ".env").write_text("KEY=host", encoding="utf-8")  # on the host only, not in git
    runner._mcp = SimpleNamespace(call_tool=AsyncMock())
    saved = {"result": {"step_id": 1}, "files": {".env": {"content": "KEY=box", "base": None}}}
    assert await runner.resume._restore_step(runner, saved, True) is False
    runner._mcp.call_tool.assert_not_awaited()
    assert (root / ".env").read_text(encoding="utf-8") == "KEY=host"


@pytest.mark.parametrize("module,name", [("claude_code", "ClaudeCodeAdapter"), ("prime_agent", "PrimeAgentAdapter"),
                                         ("task_harness", "TaskHarnessAdapter")])
def test_no_adapter_kills_only_the_leader_of_a_timed_out_run(module, name):
    """Killing the leader first hides its children from ``terminate_process``."""
    import importlib
    import inspect

    adapter = getattr(importlib.import_module(f"runtimes.adapters.{module}"), name)
    source = inspect.getsource(adapter)
    assert "proc.kill()" not in source and "await terminate_process(proc" in source


async def test_a_second_cancel_does_not_leave_the_task_registered(tmp_path, monkeypatch):
    from runtimes.adapters.goose import GooseAdapter

    async def _slow(*_):
        await asyncio.sleep(0.3)

    class _Fails(GooseAdapter):
        async def execute(self, spec):
            raise RuntimeExecutionError(self.RUNTIME_ID, "Timeout", spec.task_id)

    monkeypatch.setattr("runtimes.base.terminate_process", _slow)
    adapter = _Fails({})
    run = asyncio.create_task(adapter.execute(TaskSpec(task_id="t", instruction="x", workspace_path=str(tmp_path))))
    await asyncio.sleep(0.05)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert adapter._execution_tracker().status("t").state != "running"


def _show(root, path, rev="HEAD"):
    argv = ["git", "show", f"{rev}:{path}"]
    done = subprocess.run(argv, cwd=root, capture_output=True, text=True)  # nosec - constant git argv
    return done.stdout if done.returncode == 0 else None


def _log(root, path):
    """Contents of *path* in each commit after the first, oldest first."""
    argv = ["git", "rev-list", "--reverse", "HEAD"]
    shas = subprocess.run(argv, cwd=root, capture_output=True, text=True).stdout.split()  # nosec - constant git argv
    return [_show(root, path, sha) for sha in shas[1:]]


def _replaying(root, steps, sandbox=False):
    runner = _Runner(root)
    if sandbox:
        runner._mcp = SimpleNamespace(extract_changes_to_worktree=AsyncMock())
    runner.resume.steps = [{"result": {"step_id": n, "changed_files": reported}, "files": files}
                           for n, (files, reported) in enumerate(steps, 1)]
    return runner


def _is(content, base=None):
    return {"content": content, "base": base}


@pytest.mark.parametrize("sandbox", [False, True])
@pytest.mark.parametrize("path,base", [("f1.md", None), ("README.md", "digest")])
def test_a_file_that_a_later_command_moved_is_committed_as_reported(tmp_path, path, base, sandbox):
    """As in an uninterrupted run, which commits the step before the command runs."""
    root = _repo(tmp_path / "r")
    runner = _replaying(root, [({path: _is("one", base)}, [path]), ({"f2.md": _is("two")}, ["f2.md"]),
                               ({path: _is(None, base), "moved.md": _is("one")}, [])], sandbox)
    assert len(runner._commit_restored(runner.resume, PLAN)) == 2
    assert _show(root, path) == "one" and _show(root, "f2.md") == "two" and _show(root, "moved.md") is None
    assert (root / path).exists() is sandbox and (root / "moved.md").exists()


def test_an_unreported_later_edit_is_not_committed_under_the_earlier_report(tmp_path):
    root = _repo(tmp_path / "r")
    runner = _replaying(root, [({"f1.md": _is("reported")}, ["f1.md"]), ({"f1.md": _is("by a command")}, []),
                               ({"f2.md": _is("two")}, ["f2.md"])])
    assert len(runner._commit_restored(runner.resume, PLAN)) == 2
    assert _log(root, "f1.md") == ["reported", "reported"] and _log(root, "f2.md") == [None, "two"]
    assert (root / "f1.md").read_text(encoding="utf-8") == "by a command"


def test_a_file_reported_twice_gets_a_commit_per_step_and_a_reported_deletion_counts(tmp_path):
    root = _repo(tmp_path / "r")
    runner = _replaying(root, [({"f1.md": _is("one")}, ["f1.md"]), ({"f1.md": _is("two")}, ["f1.md"]),
                               ({"f1.md": _is(None)}, ["f1.md"])], sandbox=True)
    assert len(runner._commit_restored(runner.resume, PLAN)) == 3
    assert _log(root, "f1.md") == ["one", "two", None] and not (root / "f1.md").exists()


@pytest.mark.parametrize("sandbox", [False, True])
def test_a_file_reported_with_a_leading_dot_is_the_same_file(tmp_path, sandbox):
    root = _repo(tmp_path / "r")
    both = {"./a.md": _is("one"), "a.md": _is("one")}
    runner = _replaying(root, [(both, ["./a.md"]), ({"a.md": _is(None), "c.md": _is("one")}, []),
                               ({"b.md": _is("two")}, ["b.md"])], sandbox)
    assert len(runner._commit_restored(runner.resume, PLAN)) == 2
    assert _show(root, "a.md") == "one" and _show(root, "b.md") == "two"
    gone = {"./b.md": _is(None), "b.md": _is(None)}
    runner = _replaying(root, [({"b.md": _is("two")}, ["b.md"]), (gone, ["./b.md"])], sandbox)
    runner._commit_restored(runner.resume, PLAN)
    assert _show(root, "b.md") is None and not (root / "b.md").exists()


def test_a_file_that_git_refuses_does_not_drop_the_files_of_other_steps(tmp_path):
    root = _repo(tmp_path / "r")
    (root / ".gitignore").write_text("f1.md\n", encoding="utf-8")
    runner = _replaying(root, [({p: _is("x")}, [p]) for p in ("f1.md", "f2.md")])
    assert len(runner._commit_restored(runner.resume, PLAN)) == 1
    assert _show(root, "f2.md") == "x" and _show(root, "f1.md") is None


@pytest.mark.parametrize("first,then", [("a", "a/b"), ("d/a", "d")])
async def test_a_swap_over_separate_steps_is_redone_and_leaves_the_name_free(tmp_path, first, then):
    root = _repo(tmp_path / "r")
    runner = _Runner(root)
    runner.resume.revision = "HEAD"
    for n, content in ((1, "x"), (2, None)):
        saved = {"result": {"step_id": n, "changed_files": [first]}, "files": {first: _is(content)}}
        assert await runner.resume._restore_step(runner, saved, True)
    saved = {"result": {"step_id": 3, "changed_files": [then]}, "files": {then: _is("y")}}
    assert await runner.resume._restore_step(runner, saved, True) is False
    assert len(runner._commit_restored(runner.resume, PLAN)) == 2
    assert not (root / first).exists() and not (root / then).exists()  # no empty folder either


def test_a_temporary_file_that_no_step_reported_is_not_left_on_the_host(tmp_path):
    """Left there, it would block a folder of that name when the sandbox's files are copied back."""
    root = _repo(tmp_path / "r")
    runner = _replaying(root, [({"a": _is("tmp")}, []), ({"a": _is(None)}, []),
                               ({"b.md": _is("two")}, ["b.md"])], sandbox=True)
    assert len(runner._commit_restored(runner.resume, PLAN)) == 1
    assert not (root / "a").exists()


@pytest.mark.skipif(_bash() is None, reason="needs a POSIX shell")
async def test_a_folder_named_like_a_removed_temporary_file_is_copied_back_and_committed(tmp_path):
    """Unreported ``a`` was created and deleted; the redone step then reports ``a/b``."""
    root = _repo(tmp_path / "r")
    runner = _replaying(root, [({"a": _is("tmp")}, []), ({"a": _is(None)}, [])])
    runner._mcp = await _seeded(tmp_path / "box", root)
    assert runner._commit_restored(runner.resume, PLAN) == []
    (tmp_path / "box" / "a").mkdir()
    (tmp_path / "box" / "a" / "b").write_bytes(b"inner\n")
    await runner._sync_sandbox_to_host()
    assert runner._commit_step("redone step", ["a/b"])
    assert _show(root, "a/b") == "inner\n"


async def test_deleting_in_the_sandbox_also_removes_the_folder_it_leaves_empty(tmp_path):
    runner = _Runner(_repo(tmp_path / "r"))
    runner._mcp = SimpleNamespace(call_tool=AsyncMock(return_value='{"exit_code": 0}'))
    await runner.resume._write(runner, "d e/a.md", None)
    assert "rmdir -p -- 'd e'" in runner._mcp.call_tool.await_args.args[1]["cmd"]


async def test_a_step_that_swaps_a_file_and_a_folder_is_redone_and_earlier_steps_are_kept(tmp_path):
    root = _repo(tmp_path / "r")
    (root / "a").write_text("file", encoding="utf-8")
    runner = _Runner(root)
    runner.resume.revision = "HEAD"
    swap = {"result": {"step_id": 2}, "files": {"a": _is(None), "a/b": _is("inner")}}
    assert await runner.resume._restore_step(runner, swap, True) is False
    assert (root / "a").read_text(encoding="utf-8") == "file"


async def test_a_change_the_sandbox_did_not_confirm_is_not_restored(tmp_path):
    from agent.mcp_client import MCPUnavailableError

    root = _repo(tmp_path / "r")
    runner = _Runner(root)
    runner._mcp = SimpleNamespace(call_tool=AsyncMock(side_effect=MCPUnavailableError("down")))
    for content in (None, "new"):
        with pytest.raises(MCPUnavailableError):
            await runner.resume._write(runner, "README.md", content)
    assert (root / "README.md").exists()


async def test_changes_are_unknown_when_the_tracked_files_cannot_be_listed(tmp_path):
    resume = RunResume("t1", "fp", tmp_path)  # not a git repository
    assert await resume._tracked() is None and resume._base_paths is None
    resume._tree, resume._working_tree = "a", AsyncMock(return_value="b")
    resume._git_in = AsyncMock(return_value=":100644 100644 0 1 M\t.tox/kept.md\n")
    assert await resume._changes(None) is None


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="needs process groups")
async def test_the_group_is_stopped_after_its_leader_has_exited(tmp_path):
    from runtimes.tracking import spawn_process, terminate_process

    # The child holds stderr open and outlives the shell that started it.
    proc = await spawn_process("sh", "-c", "sleep 60 >/dev/null & echo $!", stdout=asyncio.subprocess.PIPE,
                               stderr=asyncio.subprocess.PIPE)
    child = int(await proc.stdout.readline())
    await proc.wait()
    os.kill(child, 0)  # still there
    await terminate_process(proc, 1.0)
    await asyncio.wait_for(proc.stderr.read(), timeout=5)  # ends only once the child is gone


async def test_a_harness_leftover_holding_stderr_cannot_hang_the_stream(tmp_path, monkeypatch):
    from runtimes.adapters import task_harness

    class _Pipe:
        def __init__(self, lines=()):
            self.lines = list(lines)

        async def readline(self):
            return self.lines.pop(0)

        async def read(self):
            await asyncio.sleep(60)

    proc = SimpleNamespace(pid=None, returncode=0, stdout=_Pipe([b'{"type": "done", "text": "ok"}\n']), stderr=_Pipe())
    stopped = AsyncMock()
    monkeypatch.setattr(task_harness, "spawn_process", AsyncMock(return_value=proc))
    monkeypatch.setattr(task_harness, "terminate_process", stopped)
    monkeypatch.setattr(task_harness.shutil, "which", lambda _name: "harness")
    adapter = task_harness.TaskHarnessAdapter({})
    spec = TaskSpec(task_id="t", instruction="x", workspace_path=str(tmp_path), timeout_sec=1)

    async def _run():
        return [chunk async for chunk in adapter.stream_execute(spec)]

    with pytest.raises(RuntimeExecutionError):
        await asyncio.wait_for(_run(), timeout=10)
    stopped.assert_awaited()


async def test_a_step_that_failed_for_good_ends_the_run_and_starts_fresh(tmp_path):
    class Fails(_Runner):
        async def _execute_step(self, goal, step, *a, **kw):
            result = await super()._execute_step(goal, step, *a, **kw)
            return {**result, "status": "failed", "issues": ["tests fail"]} if step["id"] == 2 else result

    first = Fails(_repo(tmp_path / "a"))
    result = await first.go()
    assert first.ran == [1, 2] and "interrupted" not in result
    assert result["steps"][-1]["issues"] == ["tests fail"]
    second = _Runner(_repo(tmp_path / "b"))
    await second.go()
    assert second.planned == 1, "the next attempt plans with the reason instead of repeating the step"


async def test_the_next_planner_is_told_why_the_step_failed(tmp_path, monkeypatch):
    from agent import lessons

    monkeypatch.setattr(lessons, "_store", lessons.LessonStore(tmp_path / "lessons.db"))

    class Fails(_Runner):
        async def _execute_step(self, goal, step, *a, **kw):
            return {**await super()._execute_step(goal, step, *a, **kw), "status": "failed", "issues": ["clock mixes units"]}

    await Fails(_repo(tmp_path / "a")).go()
    planner = AgentRunner(ollama_base="http://localhost:1", workspace_root=_repo(tmp_path / "b"))
    planner._chat_json = AsyncMock(return_value=PLAN.model_dump())
    await planner._generate_plan("x", [], None, 30)
    assert "clock mixes units" in str(planner._chat_json.await_args.args[1])


@pytest.mark.parametrize("fails_at,interrupted,next_ran", [(2, "time_budget", [2, 3]), (1, None, [1, 2, 3])])
async def test_a_repair_that_did_not_fit_goes_first_next_time(tmp_path, fails_at, interrupted, next_ran):
    """Only once: a step that had the whole budget to itself and still failed is a failure."""
    class NoTime(_Runner):
        def _exploration_time_up(self, share=0.6, expected_s=0.0):
            return True

        async def _execute_step(self, goal, step, *a, **kw):
            result = await super()._execute_step(goal, step, *a, **kw)
            return result if step["id"] != fails_at else {
                **result, "status": "failed", "failure_phase": "empirical_verification", "issues": ["tests fail"]}

    result = await NoTime(_repo(tmp_path / "a")).go()
    assert result.get("interrupted") == interrupted
    second = _Runner(_repo(tmp_path / "b"))
    await second.go()
    assert second.ran == next_ran


async def test_a_failed_step_is_final_even_without_a_brain_for_the_judge(tmp_path):
    class Fails(_Runner):
        async def _execute_step(self, goal, step, *a, **kw):
            return {**await super()._execute_step(goal, step, *a, **kw), "status": "failed", "issues": ["tests fail"]}

    result = await Fails(_repo(tmp_path / "a"), judge=RuntimeError(DOWN)).go()
    assert "interrupted" not in result
    assert result["judge"]["verdict"] == "REJECTED" and "tests fail" in result["judge"]["notes"]
