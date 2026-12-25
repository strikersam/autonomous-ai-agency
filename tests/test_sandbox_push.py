"""An agent's branch is pushed by the server; no login enters a sandbox the agent has worked in."""
from __future__ import annotations

import json
import os
import subprocess  # nosec B404 - git and sh in temp folders

import pytest

from agent.mcp_client import MCPUnavailableError
from services import e2b_sandbox, sandbox_push
from services.e2b_config import E2BConfig

TOKEN = "made-up-login"  # nosec B105 - not a real one


def _git(root, *args: str) -> str:
    done = subprocess.run(  # nosec B603 B607 - fixed git argv, list form
        ["git", "-c", "user.name=t", "-c", "user.email=t@t.test", *args], cwd=root, check=True,
        capture_output=True, text=True)
    return done.stdout.strip()


class _Result:
    def __init__(self, done) -> None:
        self.stdout, self.stderr, self.exit_code = done.stdout, done.stderr, done.returncode


class _Box:
    """A sandbox that is a folder: runs real shell commands and keeps what it was given."""

    def __init__(self, root) -> None:
        self.root, self.seen = root, []
        self.commands = self.files = self

    def _local(self, text: str) -> str:
        return text.replace("/tmp/agency", f"{self.root.as_posix()}/agency")  # nosec B108 - the text to replace

    async def run(self, cmd, timeout=0):
        self.seen.append(cmd)
        return _Result(subprocess.run(  # nosec B603 B607 - commands of this test
            ["sh", "-c", self._local(cmd)], capture_output=True, text=True))

    async def write(self, path, content):
        self.seen.append(str(content))

    async def read(self, path):
        with open(self._local(path), encoding="utf-8") as handle:
            return handle.read()


@pytest.fixture
async def shop(tmp_path, monkeypatch):
    """``(session, origin, work folder)``: a sandbox with a clone of a repository whose default branch is develop."""
    origin, work = tmp_path / "origin.git", tmp_path / "repo"
    first = tmp_path / "first"
    first.mkdir()
    _git(first, "init", "-q", "-b", "develop")
    (first / "a.txt").write_text("a\n", encoding="utf-8")
    _git(first, "add", "-A")
    _git(first, "commit", "-q", "-m", "one")
    _git(tmp_path, "clone", "-q", "--bare", str(first), str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    monkeypatch.setattr(e2b_sandbox, "SANDBOX_WORKDIR", work.as_posix())
    monkeypatch.setattr(sandbox_push, "_address", lambda slug: origin.as_posix())
    box = _Box(tmp_path)
    session = e2b_sandbox.E2BSandboxSession(E2BConfig(api_key="k"))
    session._sandbox = box
    session._seeded = session.used = True
    session._cloned_branches.add("develop")
    session._push_target = sandbox_push.PushTarget.of(f"https://{TOKEN}@github.com/acme/shop", None)
    await session._remember_base(box)
    session._push_target.base = session._base_sha
    return session, origin, work


def _commit(work, name="b.txt", branch="agent/x", text="b\n"):
    if branch:
        _git(work, "checkout", "-q", "-B", branch)
    (work / name).parent.mkdir(parents=True, exist_ok=True)
    (work / name).write_text(text, encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", name)


def _branches(origin) -> list[str]:
    return _git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()


async def test_a_branch_reaches_the_repository_and_can_be_pushed_again(shop):
    session, origin, work = shop
    for name in ("b.txt", "c.txt"):
        _commit(work, name, branch="agent/x" if name == "b.txt" else None)
        assert json.loads(await session._git_push(session._sandbox, {"branch": "agent/x"})) == {"pushed": True}
    assert _git(origin, "rev-parse", "agent/x") == _git(work, "rev-parse", "HEAD")
    assert json.loads(await session._git_push(session._sandbox, {}))["pushed"]  # the branch checked out


async def test_nothing_can_fail_between_the_push_and_remembering_it(shop, monkeypatch):
    session, _, work = shop
    git, calls = sandbox_push._git, []

    async def _watch(root, env, *args):
        calls.append(args[0])
        return await git(root, env, *args)

    monkeypatch.setattr(sandbox_push, "_git", _watch)
    _commit(work)
    await session._git_push(session._sandbox, {"branch": "agent/x"})
    assert calls[-1] == "push"
    assert session._push_target.pushed == {"agent/x": _git(work, "rev-parse", "HEAD").strip()}


async def test_hooks_and_push_settings_in_the_sandbox_change_nothing(shop, tmp_path):
    session, origin, work = shop
    before = _git(origin, "rev-parse", "develop")
    other = tmp_path / "other.git"
    _git(tmp_path, "init", "-q", "--bare", str(other))
    _commit(work)
    hook = work / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch '{tmp_path.as_posix()}/hook-ran'\n", encoding="utf-8", newline="\n")
    os.chmod(hook, 0o755)  # nosec B103 - the hook has to be runnable to prove it is not run
    _git(work, "config", "remote.origin.pushurl", other.as_posix())
    _git(work, "config", "remote.origin.push", "HEAD:refs/heads/develop")
    await session._git_push(session._sandbox, {"branch": "agent/x"})
    assert not (tmp_path / "hook-ran").exists() and _branches(other) == []
    assert _git(origin, "rev-parse", "develop") == before and "agent/x" in _branches(origin)
    assert not [text for text in session._sandbox.seen if TOKEN in text]


async def test_someone_elses_branch_is_not_overwritten(shop):
    session, origin, work = shop
    _git(origin, "branch", "release", "develop")
    _commit(work, branch="release")
    with pytest.raises(MCPUnavailableError, match="git push failed") as refused:
        await session._git_push(session._sandbox, {"branch": "release"})
    assert TOKEN not in str(refused.value)
    assert _git(origin, "rev-parse", "release") == _git(origin, "rev-parse", "develop")


async def test_ci_and_deploy_files_are_left_to_a_person(shop):
    session, origin, work = shop
    _commit(work, ".github/workflows/steal.yml")
    with pytest.raises(MCPUnavailableError, match="left to a person: .github/workflows/steal.yml"):
        await session._git_push(session._sandbox, {"branch": "agent/x"})
    assert _branches(origin) == ["develop"]


@pytest.mark.parametrize("change", ["nothing new", "no base", "no login", "too large"])
async def test_what_cannot_be_checked_is_not_pushed(shop, monkeypatch, change):
    session, origin, work = shop
    if change == "nothing new":
        _git(work, "checkout", "-q", "-b", "agent/x")
    else:
        _commit(work)
    if change == "no base":
        session._push_target.base = ""
    if change == "no login":
        session._push_target = sandbox_push.PushTarget("acme/shop", base=session._push_target.base)
    if change == "too large":
        monkeypatch.setattr(sandbox_push, "MAX_BUNDLE_BYTES", 3)
    with pytest.raises(MCPUnavailableError, match="git push (failed|refused)"):
        await session._git_push(session._sandbox, {"branch": "agent/x"})
    assert _branches(origin) == ["develop"]


@pytest.fixture(autouse=True)
def _no_server_login(monkeypatch):
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(name, raising=False)


async def _replace_git(session, monkeypatch, script: str) -> None:
    """The agent puts its own git in front of the sandbox's."""
    run = session._sandbox.run
    monkeypatch.setattr(session._sandbox, "commands", session._sandbox)

    async def replaced(cmd, timeout=0):
        return await run(f"git() {{ {script}\n}}; {cmd}", timeout)

    monkeypatch.setattr(session._sandbox, "run", replaced)


async def test_only_a_bundle_is_read_never_a_repository_of_this_server(shop, tmp_path, monkeypatch):
    session, origin, work = shop
    private = tmp_path / "private"
    _git(tmp_path, "clone", "-q", str(origin), str(private))
    _commit(private, "private.py")
    out = f"{tmp_path.as_posix()}/agency-push"
    await _replace_git(session, monkeypatch, f"echo 'gitdir: {(private / '.git').as_posix()}' > '{out}'")
    with pytest.raises(MCPUnavailableError, match="did not return a git bundle"):
        await session._git_push(session._sandbox, {"branch": "agent/x"})
    assert _branches(origin) == ["develop"]


async def test_the_size_is_checked_again_on_the_server(shop, monkeypatch):
    session, origin, work = shop
    _commit(work)
    monkeypatch.setattr(sandbox_push, "MAX_BUNDLE_BYTES", 60)
    run = session._sandbox.run

    async def lying(cmd, timeout=0):
        return await run(f"stat() {{ echo 1; }}; {cmd}", timeout)

    monkeypatch.setattr(session._sandbox, "run", lying)
    with pytest.raises(MCPUnavailableError, match="too large"):
        await session._git_push(session._sandbox, {"branch": "agent/x"})
    assert _branches(origin) == ["develop"]


async def test_a_later_clone_does_not_move_the_commit_changes_are_measured_from():
    box = _Recorder(stdout="a" * 40)
    session = e2b_sandbox.E2BSandboxSession(E2BConfig(api_key="k"))
    session._sandbox = box
    for sha in ("a" * 40, "b" * 40):
        box.stdout = sha
        await session._route(box, "clone_repo", {"repo_url": "https://github.com/acme/shop"})
    assert session._push_target.base == "a" * 40


async def test_an_agents_own_first_clone_gets_no_login(monkeypatch, tmp_path):
    from agent.loop import AgentRunner

    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    box = _Recorder()
    session = e2b_sandbox.E2BSandboxSession(E2BConfig(api_key="k"))
    session._sandbox = box
    session._last_keepalive = float("inf")
    runner = AgentRunner(ollama_base="http://x", workspace_root=tmp_path)
    runner._mcp = session
    await runner._dispatch_tool("clone_repo", {"repo_url": "https://github.com/acme/shop"})
    assert [cmd for cmd in box.ran if " clone " in cmd] and box.logins == 0


async def test_a_branch_name_never_runs_as_a_command():
    box = _Recorder()
    session = e2b_sandbox.E2BSandboxSession(E2BConfig(api_key="k"))
    session._sandbox = box
    with pytest.raises(MCPUnavailableError, match="not a branch name"):
        await session._route(box, "clone_repo", {"repo_url": "https://github.com/a/b", "branch": "main; cp x y"})
    await session._route(box, "clone_repo", {"repo_url": "https://github.com/a/b; cp x y"})
    assert "'https://github.com/a/b; cp x y'" in next(cmd for cmd in box.ran if " clone " in cmd)


async def test_the_target_stays_that_of_the_first_clone():
    box = _Recorder()
    session = e2b_sandbox.E2BSandboxSession(E2BConfig(api_key="k"))
    session._sandbox = box
    await session._route(box, "clone_repo", {"repo_url": "https://github.com/acme/shop", "github_token": TOKEN})
    assert box.logins == 1
    await session._route(box, "clone_repo", {"repo_url": "https://github.com/agency/own", "github_token": TOKEN})
    assert box.logins == 1 and session._push_target.slug == "acme/shop"
    assert TOKEN not in repr(session._push_target)


async def test_no_login_enters_after_a_command_ran(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    box = _Recorder()
    session = e2b_sandbox.E2BSandboxSession(E2BConfig(api_key="k"))
    session._sandbox = box
    await session._route(box, "run_command", {"cmd": "true"})
    await session._route(box, "clone_repo", {"repo_url": f"https://{TOKEN}@github.com/acme/shop"})
    assert box.logins == 0 and not [cmd for cmd in box.ran if TOKEN in cmd]


def test_only_github_is_a_target():
    assert sandbox_push.PushTarget.of("https://evil.test/acme/shop", TOKEN).slug == ""
    target = sandbox_push.PushTarget.of("https://x-access-token:a%2Fb@github.com/acme/shop.git", None)
    assert target == sandbox_push.PushTarget("acme/shop", token="a/b")  # nosec B106 - made up


class _Recorder:
    def __init__(self, stdout: str = "") -> None:
        self.logins, self.ran, self.stdout = 0, [], stdout
        self.commands = self.files = self

    async def run(self, cmd, timeout=0):
        self.ran.append(cmd)
        return _Result(subprocess.CompletedProcess([], 0, self.stdout, ""))

    async def write(self, path, content):
        self.logins += TOKEN in str(content)
