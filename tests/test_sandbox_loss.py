"""tests/test_sandbox_loss.py — tasks stay off the app's server and outlive a lost sandbox.

A task whose sandbox cannot open, drops or fills up must not go on on the app's own
server: it waits, and the next run goes on from the step that failed.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.mcp_client import MCPUnavailableError
from runtimes.adapters import internal_agent
from runtimes.base import TaskResult, TaskSpec
from services import e2b_sandbox, hoody_sandbox, sandbox_loss
from services.sandbox_loss import SandboxLost
from tasks import outage
from tasks import service as svc
from tasks.models import Task, TaskStatus
from tests.test_hoody_sandbox import _docker_up, ssh_box  # noqa: F401 - fixture
from tests.test_task_resume_and_outage import PLAN, _LocalBox, _repo, _seeded


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(sandbox_loss, "_PROBE_WAITS_S", (0.0, 0.0))
    monkeypatch.delenv("TASKS_ONLY_IN_SANDBOX", raising=False)


@pytest.fixture
def sandbox_set_up(monkeypatch):
    monkeypatch.setenv("E2B_ENABLED", "true")
    monkeypatch.setenv("E2B_API_KEY", "e2b_dummy")


class _Box(_LocalBox):
    """A local folder as sandbox that can go away, or answer one command in a given way."""

    down = False
    free_kb = 10_000_000

    def __init__(self, box):
        super().__init__(box)
        self.answers: dict[str, object] = {}

    async def run(self, cmd, timeout=0):
        if self.down:
            raise ConnectionError("connection lost")
        if cmd.startswith("df "):
            return SimpleNamespace(exit_code=0, stdout=f"{self.free_kb}\n", stderr="")
        for part, answer in self.answers.items():
            if part in cmd:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return await super().run(cmd, timeout)

    async def write(self, path, content):
        if self.down:
            raise ConnectionError("connection lost")
        await super().write(path, content)


async def _session(tmp_path, *, required=True):
    host = _repo(tmp_path / "host")
    session = await _seeded(tmp_path / "box", host)
    session._sandbox, session.required = _Box(tmp_path / "box"), required
    return session, host


# ── the session ──────────────────────────────────────────────────────────────

async def test_a_dropped_sandbox_stops_the_run_and_every_later_call(tmp_path):
    session, _ = await _session(tmp_path)
    session._sandbox.down = True
    for name, args in (("run_command", {"cmd": "ls"}), ("read_file", {"path": "README.md"}),
                       ("apply_diff", {"path": "a.md", "new_content": "x"})):
        with pytest.raises(SandboxLost):
            await session.call_tool(name, args)
    assert not isinstance(SandboxLost("x"), Exception), "the loop's `except Exception` would swallow it"


async def test_a_short_drop_is_not_a_loss(tmp_path):
    session, _ = await _session(tmp_path)
    session._sandbox.answers["cat big"] = ConnectionError("reset")
    data = json.loads(await session.call_tool("run_command", {"cmd": "cat big"}))
    assert data["exit_code"] == 124 and "no result" in data["stderr"]  # told, not re-run on the host
    assert session.lost is None


async def test_without_the_requirement_the_old_fallback_stays(tmp_path):
    session, _ = await _session(tmp_path, required=False)
    session._sandbox.down = True
    with pytest.raises(MCPUnavailableError):
        await session.call_tool("run_command", {"cmd": "ls"})


@pytest.mark.parametrize("free_kb, lost", [(10, True), (10_000_000, False)])
async def test_a_full_disk_is_a_loss_only_when_the_disk_is_full(tmp_path, free_kb, lost):
    session, _ = await _session(tmp_path)
    session._sandbox.free_kb = free_kb
    session._sandbox.answers["pip install"] = SimpleNamespace(
        exit_code=1, stdout="", stderr="OSError: [Errno 28] No space left on device")
    call = session.call_tool("run_command", {"cmd": "pip install x"})
    if lost:
        with pytest.raises(SandboxLost, match="disk is full"):
            await call
    else:
        assert json.loads(await call)["exit_code"] == 1


async def test_a_disk_that_fills_while_the_source_is_unpacked_is_a_loss(tmp_path):
    session, host = await _session(tmp_path)
    session._sandbox.free_kb = 10
    session._sandbox.answers["tar xzf"] = SimpleNamespace(
        exit_code=2, stdout="", stderr="tar: a: Cannot write: No space left on device")
    with pytest.raises(SandboxLost):
        await session.seed_from_worktree(str(host))


async def test_edits_that_cannot_be_copied_back_are_not_reported_as_none(tmp_path):
    session, host = await _session(tmp_path)
    session._sandbox.down = True
    with pytest.raises(SandboxLost):
        await session.extract_changes_to_worktree(str(host))


async def test_build_output_does_not_come_back_to_the_app(tmp_path, monkeypatch):
    monkeypatch.setattr(e2b_sandbox, "_MAX_EXTRACT_BYTES", 1000)
    monkeypatch.setattr(e2b_sandbox, "_MAX_EXTRACT_TOTAL", 1500)
    session, host = await _session(tmp_path)
    box = tmp_path / "box"
    (box / "with space.md").write_text("s" * 100)
    (box / "a.md").write_text("a" * 800)
    (box / "b.md").write_text("b" * 900)  # over the total
    (box / "core.bin").write_text("c" * 5000)  # over the size of one file
    assert set(await session.extract_changes_to_worktree(str(host))) == {"with space.md", "a.md"}
    assert not (host / "core.bin").exists() and not (host / "b.md").exists()


# ── the internal agent: wait, then go on from the failed step ────────────────

def _spec(repo) -> TaskSpec:
    return TaskSpec(task_id="t1", instruction="x", workspace_path=str(repo),
                    context={"resume": {"key": "t1", "fingerprint": "fp"}})


@pytest.fixture
def agent(tmp_path, monkeypatch, sandbox_set_up):
    """The real adapter and loop; planning, the steps' text and the judge are scripted."""
    seen = SimpleNamespace(ran=[], planned=0, sessions=[], drop_at=None, hosts=[])

    async def _attach(runner, spec=None, required=False):
        assert required
        n = len(seen.sessions)
        box = tmp_path / f"box{n}"
        box.mkdir()
        session = e2b_sandbox.E2BSandboxSession.__new__(e2b_sandbox.E2BSandboxSession)
        vars(session).update(
            _configs=[], _config=SimpleNamespace(timeout_sec=600, provider="hoody"), _closed=False,
            _sandbox=_Box(box), _leak_watch=None, _last_keepalive=time.time() + 1e9,
            _preview_hosts={}, _seeded=False, _base_sha=None, required=True)
        seen.sessions.append(session)
        runner._mcp = session
        return session

    async def _plan(self, *a, **kw):
        seen.planned += 1
        return PLAN.model_copy(deep=True)

    async def _step(self, goal, step, *a, **kw):
        seen.ran.append(step["id"])
        seen.hosts.append(self.tools.root)
        if step["id"] == seen.drop_at:
            self._mcp._sandbox.down = True
        path = step["files"][0]
        await self._mcp.call_tool("apply_diff", {"path": path, "new_content": "v1"})
        self._applied_content = {**self._applied_content, path: "v1"}
        return {"step_id": step["id"], "description": step["description"], "observations": [],
                "status": "applied", "changed_files": [path]}

    async def _judge(self, *a, **kw):
        return {"verdict": "APPROVED"}

    runner = internal_agent.AgentRunner
    monkeypatch.setattr(runner, "_generate_plan", _plan)
    monkeypatch.setattr(runner, "_execute_step", _step)
    monkeypatch.setattr(runner, "_chat_json", _judge)
    monkeypatch.setattr("services.e2b_sandbox.maybe_attach_e2b", _attach)
    monkeypatch.setattr("services.workflow_orchestrator.is_legacy_mode", lambda: True)
    return seen


async def test_a_task_goes_on_from_the_failed_step_in_a_new_sandbox(tmp_path, agent):
    repo = _repo(tmp_path / "repo")
    adapter = internal_agent.InternalAgentAdapter({"workspace_root": str(repo)})
    agent.drop_at = 2
    first = await adapter.execute(_spec(repo))
    assert not first.success and first.metadata["sandbox_lost"]
    assert (first.metadata["interrupted"], first.metadata["steps_done"]) == ("outage", 1)
    assert agent.ran == [1, 2]
    assert not any(Path(h).exists() for h in agent.hosts), "the app's copy must be gone while it waits"

    agent.drop_at = None
    agent.ran.clear()
    second = await adapter.execute(_spec(repo))
    assert (agent.planned, agent.ran) == (1, [2, 3])
    assert "sandbox_lost" not in second.metadata
    assert (tmp_path / "box1" / "f1.md").read_text() == "v1", "the finished step is in the new sandbox"
    assert set(second.artifacts) == {"f1.md", "f2.md", "f3.md"}


async def test_losing_the_sandbox_while_resuming_keeps_the_progress(tmp_path, agent):
    repo = _repo(tmp_path / "repo")
    adapter = internal_agent.InternalAgentAdapter({"workspace_root": str(repo)})
    agent.drop_at = 3
    await adapter.execute(_spec(repo))
    agent.drop_at = None

    write = _Box.write
    for _ in range(5):  # more often than MAX_STALLS
        n = 0

        async def _drops(self, path, content):
            nonlocal n
            if str(path).endswith(".md"):
                n += 1
                self.down = n == 2  # the first saved file goes in, the second does not
            await write(self, path, content)

        _Box.write = _drops
        try:
            assert (await adapter.execute(_spec(repo))).metadata["sandbox_lost"]
        finally:
            _Box.write = write
    agent.ran.clear()
    await adapter.execute(_spec(repo))
    assert (agent.planned, agent.ran) == (1, [3])


async def test_a_sandbox_that_will_not_open_never_runs_the_agent_here(tmp_path, monkeypatch, sandbox_set_up):
    async def _refuse(config):
        raise RuntimeError("hoody: only 12 MB free on the server after cleaning up")

    async def _run(*a, **kw):
        raise AssertionError("the agent ran on the app's server")

    monkeypatch.setattr("services.sandbox_providers.get_opener", lambda name: _refuse)
    monkeypatch.setattr(internal_agent.AgentRunner, "run", _run)
    repo = _repo(tmp_path / "repo")
    adapter = internal_agent.InternalAgentAdapter({"workspace_root": str(repo)})
    result = await adapter.execute(_spec(repo))
    assert "12 MB free" in result.metadata["sandbox_lost"]


async def test_a_sub_agent_works_in_the_same_sandbox(tmp_path, monkeypatch):
    session, host = await _session(tmp_path)
    parent = internal_agent.AgentRunner(ollama_base="http://localhost:1", workspace_root=host)
    parent._mcp, seen = session, []

    async def _run(self, *a, **kw):
        seen.append(self._mcp)
        return {"summary": "ok", "steps": []}

    monkeypatch.setattr(internal_agent.AgentRunner, "run", _run)
    await parent._spawn_subagent(instruction="look")
    assert seen == [session]


# ── the task queue ───────────────────────────────────────────────────────────

def _coordinator():
    c = svc.TaskExecutionCoordinator.__new__(svc.TaskExecutionCoordinator)
    c.workflow = SimpleNamespace(
        transition=lambda task, status, **kw: setattr(task, "status", status),
        add_comment=lambda *a, **kw: None)
    return c


def _task() -> Task:
    return Task(title="t", owner_id="u", status=TaskStatus.IN_PROGRESS)


def _lost(text="the sandbox stopped answering", done=0) -> TaskResult:
    return TaskResult(runtime_id="internal_agent", task_id="t", success=False, output=text,
                      metadata={"interrupted": "outage", "sandbox_lost": text, "steps_done": done})


def _age(task: Task) -> None:
    for entry in task.execution_log:
        entry.timestamp = time.time() - 1000 * 3600


async def test_a_lost_sandbox_requeues_the_task_soon_and_says_why():
    c, t = _coordinator(), _task()
    await c._apply_result(t, None, _lost())
    assert t.status == TaskStatus.TODO and t.pending_agent_run
    assert 0 < t.retry_not_before - time.time() <= 31
    assert "sandbox" in t.execution_log[-1].message.lower()
    assert "brain" not in t.execution_log[-1].message.lower()


async def test_waiting_ends_when_nothing_moves_but_not_while_steps_get_done():
    c, t = _coordinator(), _task()
    await c._apply_result(t, None, _lost(done=1))
    _age(t)
    await c._apply_result(t, None, _lost(done=2))
    assert t.status == TaskStatus.TODO, "a step was finished since: the wait starts anew"
    _age(t)
    await c._apply_result(t, None, _lost(done=2))
    assert t.status == TaskStatus.BLOCKED


async def test_a_full_house_is_waited_out_for_as_long_as_it_takes():
    c, t = _coordinator(), _task()
    for _ in range(12):
        await c._apply_result(t, None, _lost(f"hoody: all 2 sandbox {sandbox_loss.BUSY} for 120 s"))
        assert t.status == TaskStatus.TODO and t.retry_not_before - time.time() <= 61
        _age(t)


def test_a_task_that_names_another_runtime_still_runs_in_the_sandbox(monkeypatch, sandbox_set_up):
    c, t = _coordinator(), _task()
    c.execution_timeout_s, c.workspace_root, seen = 600.0, ".", []
    for runtime in ("e2b", "claude_code", "docker_agent", "hermes"):
        t.runtime_id = runtime
        seen.append(c._build_spec(t, None).provider_preference)
    assert seen == ["internal_agent"] * 3 + ["hermes"]
    monkeypatch.setenv("TASKS_ONLY_IN_SANDBOX", "false")
    t.runtime_id = "claude_code"
    assert c._build_spec(t, None).provider_preference == "claude_code"


def test_the_requirement_needs_a_sandbox_and_follows_the_control(monkeypatch, sandbox_set_up):
    assert sandbox_loss.sandbox_required() and sandbox_loss.health()[0] == "pass"
    monkeypatch.setenv("TASKS_ONLY_IN_SANDBOX", "false")
    assert not sandbox_loss.sandbox_required() and sandbox_loss.health()[0] == "warn"
    monkeypatch.delenv("TASKS_ONLY_IN_SANDBOX")
    monkeypatch.setenv("E2B_ENABLED", "false")
    assert not sandbox_loss.sandbox_required() and "this server" in sandbox_loss.health()[1]


@pytest.mark.parametrize("value, on", [("auto", True), (" Auto ", True), ("true", True), ("", False), ("false", False)])
def test_auto_turns_sandboxes_on_once_a_provider_is_set_up(monkeypatch, value, on):
    for key in ("RUNTIME_E2B_ENABLED", "AGENT_SANDBOX_MODE", "SANDBOX_PROVIDER", "E2B_API_KEY", "FREESTYLE_API_KEY",
                "DAYTONA_API_KEY", "INSTABOX_API_KEY", "HOODY_SSH_HOST", "HOODY_SSH_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("E2B_ENABLED", value)
    assert not sandbox_loss.sandbox_required(), "no provider: nothing to wait for"
    monkeypatch.setenv("HOODY_SSH_HOST", "agency@box")
    monkeypatch.setenv("HOODY_SSH_KEY", "k")
    assert sandbox_loss.sandbox_required() is on


def test_the_dashboard_switch_takes_effect_at_once(sandbox_set_up):
    from packages.config import control_overrides

    applied = dict(control_overrides._applied)
    try:
        control_overrides.apply_overrides({**applied, "TASKS_ONLY_IN_SANDBOX": "false"})
        assert not sandbox_loss.sandbox_required()
        control_overrides.apply_overrides({**applied, "TASKS_ONLY_IN_SANDBOX": "true"})
        assert sandbox_loss.sandbox_required()
    finally:
        control_overrides.apply_overrides(applied)


# ── the Hoody server ─────────────────────────────────────────────────────────

class _Disk:
    """An SSH connection to a server with the free space of *free*, one value per reading."""

    def __init__(self, *free):
        self.free, self.ran = list(free), []

    async def __call__(self, conn, argv, **kw):
        self.ran.append(" ".join(argv))
        out = ""
        if "df -Pm" in argv[-1]:
            out = f"Filesystem 1M Used Available Cap Mounted\n/dev/x 20000 1 {self.free.pop(0)} 9% /\n"
        return hoody_sandbox.HoodyCommandResult(out, "", 0)


@pytest.mark.parametrize("free, cleans, fails", [((9000,), False, False), ((100, 9000), True, False),
                                                 ((100, 120), True, True)])
async def test_the_server_is_cleaned_only_when_it_runs_low(monkeypatch, free, cleans, fails):
    disk = _Disk(*free)
    monkeypatch.setattr(hoody_sandbox, "_ssh", disk)
    if fails:
        with pytest.raises(RuntimeError, match="120 MB free"):
            await hoody_sandbox.make_room(None)
    else:
        await hoody_sandbox.make_room(None)
    prunes = [c for c in disk.ran if "prune" in c]
    assert bool(prunes) is cleans
    assert not any("volume" in c or "system" in c or " -a" in c for c in prunes)
    assert all("label=" in c for c in prunes if "container" in c), "only our own containers"


@pytest.mark.skipif(not _docker_up(), reason="needs a Docker daemon")
async def test_a_killed_container_is_a_loss_not_a_failed_command(ssh_box, monkeypatch):  # noqa: F811
    config, _ = ssh_box
    monkeypatch.setattr(hoody_sandbox, "_MIN_FREE_MB", 1)
    sandbox = await hoody_sandbox.open_hoody_sandbox(config)
    try:
        assert (await sandbox.commands.run("exit 3")).exit_code == 3
        subprocess.run(["docker", "rm", "-f", sandbox.sandbox_id], check=True, capture_output=True)  # nosec B603 B607
        with pytest.raises(ConnectionError):
            await sandbox.commands.run("true")
        reason = await asyncio.wait_for(sandbox_loss.reason_lost(sandbox, "/w", OSError("x")), 60)
        assert reason and "stopped answering" in reason
    finally:
        await sandbox.kill()
