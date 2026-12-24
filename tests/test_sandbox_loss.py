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
from agent import step_effects
from services import e2b_sandbox, hoody_sandbox, sandbox_extract, sandbox_loss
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
    monkeypatch.setattr(sandbox_extract, "MAX_FILE_BYTES", 1000)
    monkeypatch.setattr(sandbox_extract, "MAX_TOTAL_BYTES", 1500)
    session, host = await _session(tmp_path)
    box = tmp_path / "box"
    (box / "with space.md").write_text("s" * 100)
    (box / "a.md").write_text("a" * 800)
    (box / "b.md").write_text("b" * 900)  # over the total
    (box / "core.bin").write_text("c" * 5000)  # over the size of one file
    assert set(await session.extract_changes_to_worktree(str(host))) == {"with space.md", "a.md"}
    assert not (host / "core.bin").exists() and not (host / "b.md").exists()
    assert session.left_behind == {"b.md", "core.bin"}


async def test_names_git_would_quote_come_back_too(tmp_path):
    session, host = await _session(tmp_path)
    names = {"\u00fcn.md", 'd"q.md', "it's.md"}
    for name in names:
        (tmp_path / "box" / name).write_text(name)
    assert set(await session.extract_changes_to_worktree(str(host))) == names


async def test_deletions_moves_and_sandbox_commits_come_back(tmp_path):
    host = _repo(tmp_path / "host")
    for name in ("gone.md", "old.md", "keep.md"):
        (Path(host) / name).write_text(name)
    _git(host, "add", ".")
    _git(host, "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-qm", "more")
    session = await _seeded(tmp_path / "box", host)
    session._sandbox, session.required = _Box(tmp_path / "box"), True
    ident = "git -c user.name=a -c user.email=a@b"
    await session.call_tool("run_command", {"cmd": f"rm gone.md && git mv old.md new.md && {ident} commit -qm x"
                                                   " && echo later >> keep.md"})
    assert await sandbox_extract.deleted(session) == {"gone.md", "old.md"}
    assert set(await session.extract_changes_to_worktree(str(host))) == {"new.md", "keep.md"}
    assert not (Path(host) / "gone.md").exists() and not (Path(host) / "old.md").exists()
    assert (Path(host) / "new.md").read_text() == "old.md"
    assert (Path(host) / "README.md").exists()


async def test_a_deletion_removes_a_link_not_its_target_and_never_leaves_the_folder(tmp_path, monkeypatch):
    session, host = await _session(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text("x")
    (Path(host) / "target.md").write_text("x")
    (Path(host) / "link.md").symlink_to("target.md")

    async def _deleted(_):
        return frozenset({"link.md", "../outside.md", ".git/config"})

    monkeypatch.setattr(sandbox_extract, "deleted", _deleted)
    await session.extract_changes_to_worktree(str(host))
    assert not (Path(host) / "link.md").is_symlink() and (Path(host) / "target.md").exists()
    assert outside.exists() and (Path(host) / ".git" / "config").exists()


@pytest.mark.parametrize("damage", ["rm -rf .git", "echo junk > .git/index"])
async def test_a_broken_git_folder_is_not_read_as_no_changes(tmp_path, damage):
    session, host = await _session(tmp_path)
    await session.call_tool("run_command", {"cmd": f"echo x > a.md; {damage}"})
    with pytest.raises(SandboxLost, match="could not be copied back"):
        await session.extract_changes_to_worktree(str(host))


async def test_a_read_that_fails_because_the_sandbox_is_gone_is_a_loss(tmp_path):
    session, host = await _session(tmp_path)
    (tmp_path / "box" / "a.md").write_text("a")

    async def _drops(path, **_):
        session._sandbox.down = True
        raise ConnectionError("connection lost")

    session._sandbox.files.read = _drops
    with pytest.raises(SandboxLost):
        await session.extract_changes_to_worktree(str(host))


async def test_a_command_killed_together_with_its_sandbox_is_a_loss(tmp_path):
    session, _ = await _session(tmp_path)
    killed = SimpleNamespace(exit_code=137, stdout="", stderr="")
    session._sandbox.answers["pytest"] = killed
    assert json.loads(await session.call_tool("run_command", {"cmd": "pytest"}))["exit_code"] == 137  # out of memory

    async def _dies(cmd, timeout=0):
        session._sandbox.down = True
        session._sandbox.run = lambda *a, **kw: _Box.run(session._sandbox, *a, **kw)
        return killed

    session._sandbox.run = _dies
    with pytest.raises(SandboxLost):
        await session.call_tool("run_command", {"cmd": "pytest"})


async def test_one_unanswered_probe_is_not_a_loss():
    calls = []

    async def _run(cmd, timeout=0):
        calls.append(cmd)
        if len(calls) == 1:
            raise ConnectionError("blip")
        return SimpleNamespace(exit_code=0, stdout="", stderr="")

    box = SimpleNamespace(commands=SimpleNamespace(run=_run))
    assert await sandbox_loss.reason_lost(box, "/w", OSError("x")) is None


async def test_attaching_reports_every_reason_there_is_no_sandbox(monkeypatch, sandbox_set_up):
    monkeypatch.setattr(e2b_sandbox, "is_e2b_sdk_importable", lambda: False)
    runner = SimpleNamespace(_mcp=None)
    with pytest.raises(SandboxLost):
        await e2b_sandbox.maybe_attach_e2b(runner, required=True)
    assert await e2b_sandbox.maybe_attach_e2b(runner) is None


async def test_a_quarantined_e2b_account_does_not_keep_hoody_from_opening(monkeypatch, sandbox_set_up):
    from runtimes import quarantine

    monkeypatch.setattr(quarantine, "quarantined", lambda _: "no credit")
    monkeypatch.setattr(e2b_sandbox, "is_e2b_sdk_importable", lambda: True)

    async def _open(self):
        self._config = SimpleNamespace(provider="hoody", template="", timeout_sec=600)

    monkeypatch.setattr(e2b_sandbox.E2BSandboxSession, "open", _open)
    runner = SimpleNamespace(_mcp=None)
    assert await e2b_sandbox.maybe_attach_e2b(runner) is None
    session = await e2b_sandbox.maybe_attach_e2b(runner, required=True)
    assert session is not None and session is runner._mcp


# ── the internal agent: wait, then go on from the failed step ────────────────

def _spec(repo) -> TaskSpec:
    task_id = f"t-{Path(repo).parent.name}"  # its folder is in the shared /tmp, and suites run side by side
    return TaskSpec(task_id=task_id, instruction="x", workspace_path=str(repo),
                    context={"resume": {"key": "t1", "fingerprint": "fp"}})


@pytest.fixture
def agent(tmp_path, monkeypatch, sandbox_set_up):
    """The real adapter and loop; planning, the steps' text and the judge are scripted."""
    seen = SimpleNamespace(ran=[], planned=0, sessions=[], drop_at=None, hosts=[], extra=None)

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
        if seen.extra:
            await self._mcp.call_tool("run_command", {"cmd": seen.extra})
        return {"step_id": step["id"], "description": step["description"], "observations": [],
                "status": "applied", "changed_files": [path, *(["big.json"] if seen.extra else [])]}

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


async def _lose_at_copy(tmp_path, agent, monkeypatch, nth):
    """Run a task whose sandbox drops at the *nth* copy of its edits to the host."""
    repo, calls = _repo(tmp_path / "repo"), []
    copy = sandbox_extract.copy_back

    async def _copy(session, *a):
        calls.append(1)
        session._sandbox.down = len(calls) == nth
        return await copy(session, *a)

    monkeypatch.setattr(sandbox_extract, "copy_back", _copy)
    adapter = internal_agent.InternalAgentAdapter({"workspace_root": str(repo)})
    return adapter, repo, await adapter.execute(_spec(repo))


def _git(root, *args) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout  # nosec B603 B607


_COMMIT = "git -c user.name=a -c user.email=a@b commit -qm x"


async def _run_with_commands(tmp_path, agent, monkeypatch, commands, *, drop_at=None, verdicts=("APPROVED",)):
    """A run that commits, whose step N also runs ``commands[N]``: (commits as name-status, gate input, result)."""
    repo, seen = _repo(tmp_path / "repo"), SimpleNamespace(log="", gate=None, blockers=None)
    (repo / "src.py").write_text("x = 1\n")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-qm", "more")
    start = _git(repo, "rev-parse", "HEAD").strip()
    step, answers = internal_agent.AgentRunner._execute_step, list(verdicts)

    async def _step(self, goal, data, *a, **kw):
        self.repo_url = "https://example.invalid/r"  # or no pull request is considered; _blockers ends it
        if data["id"] > 3:  # a revision only runs its command
            result = {"step_id": data["id"], "description": "fix", "status": "applied", "changed_files": [],
                      "observations": []}
        else:
            result = await step(self, goal, data, *a, **kw)
        if commands.get(data["id"]):
            await self._mcp.call_tool("run_command", {"cmd": commands[data["id"]]})
        return result

    async def _judge(self, *a, **kw):
        seen.log = _git(self.tools.root, "log", "--reverse", "--no-renames", "--name-status", "--format=", f"{start}..")
        verdict = answers.pop(0) if len(answers) > 1 else answers[0]
        return {"verdict": verdict, "notes": "fix it"}

    async def _blockers(self, steps, plan=None, commits=None):
        seen.gate = [f for s in steps for f in step_effects.all_files(s)]
        seen.blockers = await gate(self, steps, plan, commits)
        seen.log = _git(self.tools.root, "log", "--reverse", "--no-renames", "--name-status", "--format=", f"{start}..")
        return ["stop here"]

    gate = internal_agent.AgentRunner._pr_blockers
    monkeypatch.setattr(internal_agent.AgentRunner, "_execute_step", _step)
    monkeypatch.setattr(internal_agent.AgentRunner, "_chat_json", _judge)
    monkeypatch.setattr(internal_agent.AgentRunner, "_pr_blockers", _blockers)
    monkeypatch.setenv("AGENT_AUTO_PR_ENABLED", "true")
    adapter = internal_agent.InternalAgentAdapter({"workspace_root": str(repo)})
    spec = _spec(repo)
    spec.context["auto_commit"] = True
    agent.drop_at = drop_at
    seen.result = await adapter.execute(spec)
    if drop_at:
        assert seen.result.metadata["sandbox_lost"]
        agent.drop_at = None
        seen.result = await adapter.execute(spec)
        assert agent.ran == [1, 2, 3, 3]
    seen.log = [line for line in seen.log.splitlines() if line]
    return seen


@pytest.mark.parametrize("drop_at", [None, 3])
@pytest.mark.parametrize("command, committed", [
    ("rm README.md", ["D\tREADME.md"]),
    ("mkdir lib && mv src.py lib/src.py", ["A\tlib/src.py", "D\tsrc.py"]),
    (f"git mv src.py new.py && {_COMMIT}", ["A\tnew.py", "D\tsrc.py"]),
    ("mv src.py new.py && mkdir __pycache__ && echo x > __pycache__/a.pyc", ["A\tnew.py", "D\tsrc.py"]),
    ("echo log > run.log", []),
    ("mv f2.md moved.md", ["A\tmoved.md", "f2.md never"]),
])
async def test_what_a_command_moves_or_deletes_is_committed_whole(
        tmp_path, agent, monkeypatch, drop_at, command, committed):
    """Also when the sandbox is lost afterwards and the next run commits the restored steps."""
    seen = await _run_with_commands(tmp_path, agent, monkeypatch, {2: command}, drop_at=drop_at)
    expected = ["A\tf1.md", "A\tf2.md", "A\tf3.md", *committed]
    if "f2.md never" in expected:  # the step reported it, then its command moved it
        expected = [line for line in expected if "f2.md" not in line]
    assert sorted(seen.log) == sorted(expected)


@pytest.mark.parametrize("commands", [
    {1: "mkdir lib && cp src.py lib/src.py", 2: "rm src.py"},
    {1: "mkdir lib && cp src.py lib/src.py", 3: "rm src.py"},
    {1: "rm src.py", 2: "mkdir lib && echo 'x = 1' > lib/src.py"},
])
@pytest.mark.parametrize("drop_at", [None, 3])
async def test_a_move_spread_over_steps_is_never_only_a_deletion(tmp_path, agent, monkeypatch, commands, drop_at):
    seen = await _run_with_commands(tmp_path, agent, monkeypatch, commands, drop_at=drop_at)
    assert "D\tsrc.py" in seen.log and "A\tlib/src.py" in seen.log


async def test_a_file_put_back_is_put_back_in_the_pull_request(tmp_path, agent, monkeypatch):
    seen = await _run_with_commands(
        tmp_path, agent, monkeypatch, {1: "rm src.py", 2: "git checkout -q HEAD -- src.py"})
    assert [line for line in seen.log if "src.py" in line] == ["D\tsrc.py", "A\tsrc.py"]


@pytest.mark.parametrize("fails_until, blocked", [(3, False), (9, True)])
async def test_a_failed_look_is_made_up_for_by_the_next_or_stops_the_pull_request(
        tmp_path, agent, monkeypatch, fails_until, blocked):
    looks, real = [], sandbox_extract.absent

    async def _absent(session, paths):
        looks.append(paths)
        if len(looks) < fails_until:
            raise OSError("no answer")
        return await real(session, paths)

    monkeypatch.setattr(sandbox_extract, "absent", _absent)
    seen = await _run_with_commands(tmp_path, agent, monkeypatch, {2: "mv src.py new.py"})
    assert ("A\tnew.py" in seen.log and "D\tsrc.py" in seen.log) is not blocked
    assert any("may be incomplete" in b for b in seen.blockers) is blocked


async def test_the_gate_sees_what_a_command_deleted(tmp_path, agent, monkeypatch):
    seen = await _run_with_commands(
        tmp_path, agent, monkeypatch, {2: "rm src.py .github/workflows/ci.yml"})
    said = " ".join(seen.blockers)
    assert "Protected paths changed: .github/workflows/ci.yml" in said
    assert "src.py (-1/+0, deleted)" in said and "the plan did not name" in said


async def test_what_a_command_moved_is_checked_too(tmp_path, agent, monkeypatch):
    seen = await _run_with_commands(
        tmp_path, agent, monkeypatch, {2: "rm src.py && echo 'def broken(:' > new.py"})
    assert "A\tnew.py" in seen.log
    assert any("Checks fail on the final files" in b and "new.py" in b for b in seen.blockers)


async def test_a_file_made_and_removed_in_one_run_is_gone_from_the_pull_request(tmp_path, agent, monkeypatch):
    seen = await _run_with_commands(tmp_path, agent, monkeypatch, {2: "rm f1.md"})
    assert seen.log == ["A\tf1.md", "D\tf1.md", "A\tf2.md", "A\tf3.md"]
    assert "f1.md" not in seen.result.artifacts


async def test_a_file_only_commands_knew_does_not_break_the_commit(tmp_path, agent, monkeypatch):
    seen = await _run_with_commands(tmp_path, agent, monkeypatch, {1: "echo x > tmp.txt", 2: "rm tmp.txt"})
    assert seen.log == ["A\tf1.md", "A\tf2.md", "A\tf3.md"]


async def test_a_moved_file_that_cannot_be_delivered_stops_the_task(tmp_path, agent, monkeypatch):
    seen = await _run_with_commands(
        tmp_path, agent, monkeypatch, {2: "rm src.py && head -c 6000000 /dev/zero > big.bin"})
    assert not seen.result.success and "big.bin" in seen.result.output
    assert any("big.bin" in blocker for blocker in seen.blockers)


async def test_a_run_that_only_deleted_can_be_revised_and_a_move_is_judged_as_two_files(tmp_path):
    from agent import judge_repair, pr_gate

    steps = [{"step_id": 1, "status": "applied", "changed_files": [], "deleted_files": ["a.md"]}]
    assert judge_repair.can_be_revised({"verdict": "REJECTED", "notes": "x"}, steps, 0)
    repo = _repo(tmp_path / "repo")
    base = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "mv", "README.md", "b.md")
    report = pr_gate.run_pr_gate(repo, ["README.md", "b.md"], goal="add x", base_ref=base)
    assert any("README.md" in b and "deleted" in b for b in report.blockers)


async def test_a_revision_that_only_deletes_is_a_fix_and_is_committed(tmp_path, agent, monkeypatch):
    seen = await _run_with_commands(
        tmp_path, agent, monkeypatch, {4: "rm f2.md"}, verdicts=("REJECTED", "APPROVED"))
    assert seen.log[-1] == "D\tf2.md" and "f2.md" in seen.gate
    assert seen.result.metadata["raw_result"]["judge"]["verdict"] == "APPROVED"


@pytest.mark.parametrize("command, there, not_there", [
    ("git rm -q --cached README.md", ["README.md"], []),
    ("rm README.md && mkdir README.md && echo x > README.md/a.md", ["README.md/a.md"], []),
    ("rm made.md", [], ["made.md"]),
    ("mv made.md other.md", ["other.md"], ["made.md"]),
    ("rm sub/deep/a.md && rm -r sub && echo x > sub", ["sub"], ["sub/deep/a.md"]),
])
async def test_the_copy_follows_what_happened_since_the_last_one(tmp_path, command, there, not_there):
    session, host = await _session(tmp_path)
    await session.call_tool("run_command", {"cmd": "echo x > made.md; mkdir -p sub/deep; echo x > sub/deep/a.md"})
    await session.extract_changes_to_worktree(str(host))
    await session.call_tool("run_command", {"cmd": command})
    await session.extract_changes_to_worktree(str(host))
    assert "README.md" not in await sandbox_extract.deleted(session) or not command.startswith("git rm")
    assert all((host / name).is_file() for name in there)
    assert not any((host / name).exists() for name in not_there)


async def test_an_edit_taken_back_is_taken_back_in_the_copy(tmp_path):
    session, host = await _session(tmp_path)
    before = (host / "README.md").read_text()
    await session.call_tool("run_command", {"cmd": "echo x >> README.md"})
    await session.extract_changes_to_worktree(str(host))
    assert (host / "README.md").read_text() != before
    await session.call_tool("run_command", {"cmd": "git checkout -q README.md"})
    await session.extract_changes_to_worktree(str(host))
    assert (host / "README.md").read_text() == before


async def test_a_file_that_is_not_text_is_never_written_damaged_and_a_script_stays_executable(tmp_path):
    session, host = await _session(tmp_path)
    await session.call_tool("run_command", {
        "cmd": "printf '\\211PNG\\000\\377' > logo.png; echo true > go.sh; chmod +x go.sh"})
    await session.extract_changes_to_worktree(str(host))
    assert not (host / "logo.png").exists() and "logo.png" in session.left_behind
    assert (host / "go.sh").stat().st_mode & 0o111


@pytest.mark.parametrize("raw, is_text", [("a \ufffd b\n".encode(), True), (b"a \xff b\n", False)])
async def test_a_text_that_holds_the_replacement_character_itself_is_delivered(tmp_path, raw, is_text):
    session, host = await _session(tmp_path)
    (tmp_path / "box" / "odd.md").write_bytes(raw)

    async def _read(path):  # as the real sandboxes do
        return (tmp_path / "box" / "odd.md").read_bytes().decode("utf-8", "replace")

    session._sandbox = SimpleNamespace(commands=session._sandbox.commands, files=SimpleNamespace(read=_read))
    await session.extract_changes_to_worktree(str(host))
    assert (host / "odd.md").exists() is is_text and ("odd.md" in session.left_behind) is not is_text


async def test_losing_the_sandbox_after_the_last_step_repeats_no_step(tmp_path, agent, monkeypatch):
    adapter, repo, first = await _lose_at_copy(tmp_path, agent, monkeypatch, 1)
    assert first.metadata["sandbox_lost"] and first.metadata["steps_done"] == 3
    agent.ran.clear()
    second = await adapter.execute(_spec(repo))
    assert (agent.planned, agent.ran) == (1, [])
    assert second.success and set(second.artifacts) == {"f1.md", "f2.md", "f3.md"}


async def test_losing_it_once_everything_is_copied_changes_nothing(tmp_path, agent, monkeypatch):
    _, _, result = await _lose_at_copy(tmp_path, agent, monkeypatch, 2)
    assert result.success and "sandbox_lost" not in result.metadata
    assert agent.sessions[0]._closed


async def test_losing_it_with_nothing_copied_is_never_a_success(tmp_path, agent, monkeypatch):
    monkeypatch.setattr(internal_agent.AgentRunner, "_sync_sandbox_to_host",
                        lambda self: asyncio.sleep(0, result=False))
    _, _, result = await _lose_at_copy(tmp_path, agent, monkeypatch, 1)
    assert not result.success and result.metadata["sandbox_lost"]


async def test_a_copy_that_fails_in_a_live_sandbox_is_not_a_success(tmp_path):
    session, host = await _session(tmp_path)
    session._sandbox.answers["ls-files"] = RuntimeError("git crashed")
    with pytest.raises(SandboxLost, match="could not be copied back"):
        await session.extract_changes_to_worktree(str(host))
    runner = internal_agent.AgentRunner(ollama_base="http://localhost:1", workspace_root=host)

    async def _fails(path):
        raise OSError("x")

    runner._mcp = SimpleNamespace(extract_changes_to_worktree=_fails)
    assert await runner._sync_sandbox_to_host() is False


async def test_losing_it_at_the_same_step_again_and_again_keeps_the_steps_before(tmp_path, agent):
    repo = _repo(tmp_path / "repo")
    adapter = internal_agent.InternalAgentAdapter({"workspace_root": str(repo)})
    agent.drop_at = 2
    for _ in range(5):  # more often than MAX_STALLS
        await adapter.execute(_spec(repo))
    assert (agent.planned, agent.ran) == (1, [1] + [2] * 5)


@pytest.mark.parametrize("error", [SandboxLost("gone"), RuntimeError("broken import")])
async def test_no_way_of_failing_to_attach_leaves_a_copy_or_runs_here(tmp_path, monkeypatch, sandbox_set_up, error):
    async def _attach(*a, **kw):
        raise error

    async def _run(*a, **kw):
        raise AssertionError("the agent ran on the app's server")

    copies, opened = [], internal_agent.InternalAgentAdapter._open_workspace

    async def _open(self, *a):
        made = await opened(self, *a)
        copies.append(made[0])
        return made

    monkeypatch.setattr("services.e2b_sandbox.maybe_attach_e2b", _attach)
    monkeypatch.setattr(internal_agent.AgentRunner, "run", _run)
    monkeypatch.setattr(internal_agent.InternalAgentAdapter, "_open_workspace", _open)
    repo = _repo(tmp_path / "repo")
    adapter = internal_agent.InternalAgentAdapter({"workspace_root": str(repo)})
    assert (await adapter.execute(_spec(repo))).metadata["sandbox_lost"]
    assert copies and not Path(copies[0]).exists()


async def test_a_loss_while_the_source_goes_in_cleans_up_and_waits(tmp_path, agent, monkeypatch):
    repo, copies = _repo(tmp_path / "repo"), []

    async def _seed(self, path):
        copies.append(path)
        raise SandboxLost("gone")

    monkeypatch.setattr(e2b_sandbox.E2BSandboxSession, "seed_from_worktree", _seed)
    adapter = internal_agent.InternalAgentAdapter({"workspace_root": str(repo)})
    assert (await adapter.execute(_spec(repo))).metadata["sandbox_lost"] == "gone"
    assert agent.sessions[0]._closed and not Path(copies[0]).exists() and agent.ran == []


async def test_a_file_too_large_to_deliver_is_said_to_be_missing(tmp_path, agent, monkeypatch):
    monkeypatch.setattr(sandbox_extract, "MAX_FILE_BYTES", 1000)
    agent.extra = "head -c 5000 /dev/zero > big.json"
    repo = _repo(tmp_path / "repo")
    adapter = internal_agent.InternalAgentAdapter({"workspace_root": str(repo)})
    result = await adapter.execute(_spec(repo))
    assert set(result.artifacts) == {"f1.md", "f2.md", "f3.md"}
    assert not result.success and "big.json" in result.output
    assert "big.json" in result.metadata["agent_comment"], "the next attempt must see what to change"
    c, t = _coordinator(), _task()
    await c._apply_result(t, None, result)
    assert t.status not in (TaskStatus.DONE, TaskStatus.IN_REVIEW)


async def test_no_pull_request_opens_without_a_file_that_stayed_behind(tmp_path, monkeypatch):
    from agent import pr_gate

    monkeypatch.setattr(pr_gate, "run_pr_gate", lambda *a, **kw: pr_gate.GateReport())
    runner = internal_agent.AgentRunner(ollama_base="http://localhost:1", workspace_root=tmp_path)
    runner._mcp = SimpleNamespace(left_behind=frozenset({"big.json"}))
    steps = [{"status": "applied", "changed_files": ["f1.md", "./big.json"]}]
    blockers = await runner._pr_blockers(steps)
    assert len(blockers) == 1 and "big.json" in blockers[0]
    assert await runner._pr_blockers([{"status": "applied", "changed_files": ["f1.md"]}]) == []


async def test_a_step_is_committed_without_the_file_that_stayed_behind(tmp_path):
    host = _repo(tmp_path / "host")
    runner = internal_agent.AgentRunner(ollama_base="http://localhost:1", workspace_root=host)
    runner._mcp = SimpleNamespace(left_behind=frozenset({"big.json"}))
    (Path(host) / "f3.md").write_text("x")
    assert runner._commit_step("s", ["f3.md", "./big.json"])
    assert sandbox_extract.left_out(runner._mcp, [f"{e2b_sandbox.SANDBOX_WORKDIR}/big.json"]) == ["big.json"]
    assert runner._commit_step("s", ["big.json"]) is None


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
    from agent import loop  # not the adapter's class: another test reloads this module

    session, host = await _session(tmp_path)
    parent = loop.AgentRunner(ollama_base="http://localhost:1", workspace_root=host)
    parent._mcp, seen = session, []

    async def _run(self, *a, **kw):
        seen.append(self._mcp)
        return {"summary": "ok", "steps": []}

    monkeypatch.setattr(loop.AgentRunner, "run", _run)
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
    for _ in range(5):
        await c._apply_result(t, None, _lost(done=1))
    assert 200 < t.retry_not_before - time.time() <= 481, "the pause doubles"
    _age(t)
    await c._apply_result(t, None, _lost(done=2))
    assert t.status == TaskStatus.TODO, "a step was finished since: the wait starts anew"
    for _ in range(4):
        await c._apply_result(t, None, _lost(done=2))
    _age(t)
    await c._apply_result(t, None, _lost(done=2))
    assert t.status == TaskStatus.BLOCKED


async def test_two_drops_far_apart_are_no_lasting_outage():
    c, t = _coordinator(), _task()
    await c._apply_result(t, None, _lost())
    for _ in range(3):
        await c._apply_result(t, None, _lost(f"hoody: all 2 sandbox {sandbox_loss.BUSY} for 120 s"))
    _age(t)
    await c._apply_result(t, None, _lost())
    assert t.status == TaskStatus.TODO


async def test_losses_before_a_run_that_had_a_sandbox_no_longer_count():
    c, t = _coordinator(), _task()
    for _ in range(5):
        await c._apply_result(t, None, _lost())
    outage.defer(t, outage.BrainOutage("no brain provider answered"))
    _age(t)
    await c._apply_result(t, None, _lost())
    assert t.status == TaskStatus.TODO


def test_a_lost_run_with_finished_steps_is_a_continuation():
    entry = {"event_type": outage.SANDBOX_EVENT, "metadata": {"done": 2}}
    assert outage.is_continuation({"execution_log": [entry]})
    assert not outage.is_continuation({"execution_log": [{**entry, "metadata": {"done": 0}}]})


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


@pytest.mark.parametrize("required", [True, False])
async def test_routing_never_picks_a_runtime_that_works_on_this_server(monkeypatch, sandbox_set_up, required):
    from runtimes.base import RuntimeExecutionError
    from runtimes.registry import RuntimeCapabilityRegistry
    from runtimes.routing import RoutingPolicy, RuntimeRoutingPolicyEngine
    from tests.test_runtime_governance import StubAdapter

    monkeypatch.setenv("TASKS_ONLY_IN_SANDBOX", str(required).lower())
    registry, ran = RuntimeCapabilityRegistry(), []

    async def _execute(self, spec):
        ran.append(self.RUNTIME_ID)
        raise RuntimeExecutionError(self.RUNTIME_ID, "failed", spec.task_id)

    for name in ("e2b", "aider", "internal_agent"):
        registry.register(type(name, (StubAdapter,), {"RUNTIME_ID": name, "execute": _execute})())
    health = SimpleNamespace(is_available=lambda _: True, get_health=lambda _: None)
    engine = RuntimeRoutingPolicyEngine(registry=registry, health_service=health, policy=RoutingPolicy(
        task_type_runtime_overrides={"code_generation": "e2b"},
        fallback_runtime_ids=["aider", "internal_agent"]))
    with pytest.raises(Exception):
        await engine.route_and_execute(TaskSpec(task_id="t", instruction="x", task_type="code_generation",
                                                provider_preference="aider"))
    assert (set(ran) == {"internal_agent"}) if required else (ran[:2] == ["e2b", "aider"])


@pytest.mark.parametrize("task_type", ["repo_editing", "git_operations", "code_generation", "general"])
def test_every_kind_of_task_has_a_runtime_when_a_sandbox_is_required(sandbox_set_up, task_type):
    """With the capabilities the real adapters declare."""
    from runtimes.adapters.aider import AiderAdapter
    from runtimes.adapters.e2b import E2BAdapter
    from runtimes.adapters.openhands import OpenHandsAdapter
    from runtimes.registry import RuntimeCapabilityRegistry
    from runtimes.routing import RuntimeRoutingPolicyEngine

    registry = RuntimeCapabilityRegistry()
    for adapter in (E2BAdapter(), AiderAdapter(), internal_agent.InternalAgentAdapter({})):
        registry.register(adapter)
    registry.register(OpenHandsAdapter())  # may run tasks, declares git work, and is down here
    health = SimpleNamespace(is_available=lambda name: name != "openhands", get_health=lambda _: None)
    engine = RuntimeRoutingPolicyEngine(registry=registry, health_service=health)
    assert engine._pick_runtime(task_type, "aider")[0].RUNTIME_ID == "internal_agent"


def test_without_the_requirement_a_task_nobody_can_do_still_finds_nobody(monkeypatch):
    from runtimes.registry import RuntimeCapabilityRegistry
    from runtimes.routing import RuntimeRoutingPolicyEngine

    monkeypatch.setenv("E2B_ENABLED", "false")
    registry = RuntimeCapabilityRegistry()
    registry.register(internal_agent.InternalAgentAdapter({}))
    health = SimpleNamespace(is_available=lambda _: True, get_health=lambda _: None)
    engine = RuntimeRoutingPolicyEngine(registry=registry, health_service=health)
    assert engine._pick_runtime("git_operations", None)[0] is None


async def test_the_e2b_runtime_builds_a_real_agent(tmp_path, monkeypatch, sandbox_set_up):
    from runtimes.adapters import e2b

    built = []

    async def _open(self):
        self._sandbox = _Box(tmp_path)

    async def _run(self, *a, **kw):
        built.append(self.ollama_base)
        raise SandboxLost("gone")

    monkeypatch.setattr(e2b_sandbox.E2BSandboxSession, "open", _open)
    monkeypatch.setattr(e2b_sandbox.E2BSandboxSession, "close", lambda self: asyncio.sleep(0))
    monkeypatch.setattr("agent.loop.AgentRunner.run", _run)
    result = await e2b.E2BAdapter().execute(TaskSpec(task_id="t", instruction="x", context={}))
    assert built and result.metadata["sandbox_lost"] == "gone"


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
    room = hoody_sandbox.make_room

    async def _full(conn):  # never the real cleanup: this is somebody's Docker
        raise RuntimeError("hoody: only 1 MB free on the server")

    monkeypatch.setattr(hoody_sandbox, "make_room", _full)
    try:
        refused = await hoody_sandbox.open_hoody_sandbox(config)
    except RuntimeError as exc:
        assert "1 MB free" in str(exc)
    else:
        await refused.kill()
        pytest.fail("a sandbox opened without a look at the disk")
    monkeypatch.setattr(hoody_sandbox, "make_room", room)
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
