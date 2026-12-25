"""An agent's own tools never write to a default branch, whatever its name, nor to another company's repository."""
from __future__ import annotations

import json
import subprocess  # nosec B404 - fixed git argv in a temp folder

import pytest

from agent.branch_guard import branch_refusal, is_own_repo, repo_slug, tool_refusal
from agent.loop import AgentRunner
from agent.mcp_client import MCPUnavailableError
from agent.models import AgentPlan
from agent.pr_gate import run_pr_gate

SHOP = "https://github.com/acme/shop"


@pytest.fixture(autouse=True)
def _own_repo(monkeypatch):
    monkeypatch.setattr("agent.agency._gh_repo", lambda: "agency/own")


@pytest.mark.parametrize("branch", [
    None, "", "main", "MASTER", "develop", "Develop", "refs/heads/develop", "heads/develop", "HEAD",
    "HEAD:develop", "x:develop", "+x", "--mirror", "x; git push origin develop", "x develop",
])
def test_no_write_to_a_default_branch_or_an_unclear_one(branch):
    assert branch_refusal(branch, "develop")


@pytest.mark.parametrize("branch", ["agent/task-1", "e2b-agent/t_1", "fix/a.b", "development"])
def test_a_branch_of_its_own_is_fine(branch):
    assert branch_refusal(branch, "develop") is None


def test_repository_names():
    for name in ("https://github.com/Acme/shop.web", "https://t@github.com/acme/shop.web.git", "acme/shop.web",
                 "git@github.com:acme/shop.web.git"):
        assert repo_slug(name) == "acme/shop.web"
    assert repo_slug("https://evil.test/acme/shop") == "" and repo_slug(None) == ""
    assert is_own_repo("https://github.com/Agency/own.git") and is_own_repo(None) and not is_own_repo(SHOP)


@pytest.mark.parametrize("tool,arg", [
    ("clone_repo", "repo_url"), ("github_create_branch", "repo_name"), ("github_open_pull_request", "repo_name"),
    ("github_commit_changes", "repo_name"),
])
def test_a_companys_run_writes_only_to_its_repository(tool, arg):
    def refusal(repo, one_repo=True):
        args = {arg: repo, "branch_name": "agent/x"}
        return tool_refusal(tool, args, repo_url=SHOP, base_branch="develop", one_repo=one_repo)

    assert refusal("acme/shop") is None and refusal("agency/own", one_repo=False) is None
    assert "may only work on acme/shop" in refusal("agency/own")


class _Mcp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        return "ok"


@pytest.mark.parametrize("governed", ["true", "false"])
async def test_the_runners_push_tool_asks_the_guard(monkeypatch, tmp_path, governed):
    monkeypatch.setattr("packages.governance.enforcement.governance_enabled", lambda: governed == "true")
    runner = AgentRunner(ollama_base="http://x", workspace_root=tmp_path, repo_url=SHOP, base_branch="develop")
    runner._mcp = _Mcp()
    for args in ({}, {"branch": "develop"}, {"branch": "main"}):
        assert "refused" in await runner._dispatch_tool("git_push", args)
    assert runner._mcp.calls == []
    assert await runner._dispatch_tool("git_push", {"branch": "agent/x"}) == "ok"


async def test_a_commit_through_the_api_asks_the_guard(monkeypatch, tmp_path):
    runner = AgentRunner(ollama_base="http://x", workspace_root=tmp_path, repo_url=SHOP, base_branch="develop")
    monkeypatch.setattr(runner.github, "commit_changes", lambda **kw: pytest.fail("reached GitHub"))
    out = await runner._dispatch_tool("github_commit_changes", {"repo_name": "acme/shop", "branch_name": "develop"})
    assert "protected branch" in out


# ── the sandbox itself ────────────────────────────────────────────────────


class _Result:
    def __init__(self, stdout="") -> None:
        self.stdout, self.stderr, self.exit_code = stdout, "", 0


class _Sandbox:
    """Answers the two questions a push asks; records every command."""

    def __init__(self, current="develop", remote=SHOP) -> None:
        self.current, self.remote, self.ran = current, remote, []
        self.commands = self.files = self

    async def run(self, cmd, timeout=0):
        self.ran.append(cmd)
        return _Result(self.current if "--abbrev-ref" in cmd else self.remote if "get-url" in cmd else "")

    async def write(self, *args):
        return None

    @property
    def pushes(self):
        return [c for c in self.ran if " push " in c]


async def _session(monkeypatch, sandbox):
    from services.e2b_config import E2BConfig
    from services.e2b_sandbox import E2BSandboxSession

    session = E2BSandboxSession.__new__(E2BSandboxSession)
    E2BSandboxSession.__init__(session, object.__new__(E2BConfig))
    session._sandbox = sandbox
    await session._clone_repo(sandbox, {"repo_url": SHOP, "branch": "develop"})
    return session


@pytest.mark.parametrize("args", [{}, {"branch": "develop"}, {"branch": "main"}, {"branch": "x:develop"}])
async def test_the_sandbox_never_pushes_the_branch_it_cloned(monkeypatch, args):
    sandbox = _Sandbox()
    session = await _session(monkeypatch, sandbox)
    with pytest.raises(MCPUnavailableError, match="refused"):
        await session._git_push(sandbox, args)
    assert sandbox.pushes == []


async def test_a_second_clone_does_not_open_the_first_branch(monkeypatch):
    sandbox = _Sandbox()
    session = await _session(monkeypatch, sandbox)
    await session._clone_repo(sandbox, {"repo_url": SHOP, "branch": "agent/x"})
    with pytest.raises(MCPUnavailableError, match="protected"):
        await session._git_push(sandbox, {"branch": "develop"})


async def test_a_push_names_its_target_and_stays_on_the_cloned_repository(monkeypatch):
    sandbox = _Sandbox(current="agent/x")
    session = await _session(monkeypatch, sandbox)
    assert json.loads(await session._git_push(sandbox, {})) == {"pushed": True}
    assert sandbox.pushes[0].endswith("origin agent/x:refs/heads/agent/x")
    sandbox.remote = "https://github.com/agency/own"
    with pytest.raises(MCPUnavailableError, match="not the repository"):
        await session._git_push(sandbox, {"branch": "agent/x"})
    assert len(sandbox.pushes) == 1


# ── the checks before a pull request ──────────────────────────────────────


@pytest.mark.parametrize("path", [
    "index.html", "about.html", "robots.txt", "public/sitemap.xml", "src/pages/About.tsx", "server.js"])
def test_another_project_needs_no_agency_changelog(tmp_path, path):
    assert run_pr_gate(tmp_path, [path], project_rules=False).blockers == []
    assert run_pr_gate(tmp_path, [path]).blockers  # the agency's own project keeps its rules


@pytest.mark.parametrize("path", [".github/workflows/ci.yml", "Dockerfile", ".claude/settings.json", "netlify.toml"])
def test_deploy_and_ci_files_stay_protected_everywhere(tmp_path, path):
    assert "Protected paths" in run_pr_gate(tmp_path, [path], project_rules=False).blockers[0]


def _git(root, *args):
    subprocess.run(  # nosec B603 B607 - fixed git argv, list form
        ["git", "-c", "user.name=t", "-c", "user.email=t@t.test", *args], cwd=root, check=True, capture_output=True)


@pytest.mark.parametrize("repo,opens", [(SHOP, True), ("https://github.com/agency/own", False)])
async def test_a_runs_changes_are_checked_by_the_rules_of_its_repository(tmp_path, repo, opens):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "start")
    (tmp_path / "index.html").write_text("<title>Shop</title>\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "title")
    runner = AgentRunner(ollama_base="http://x", workspace_root=tmp_path, repo_url=repo, base_branch="develop")
    plan = AgentPlan(goal="Add a title", steps=[
        {"id": 1, "description": "title", "type": "edit", "files": ["index.html"]}])
    steps = [{"status": "applied", "changed_files": ["index.html"]}]
    blockers = await runner._pr_blockers(steps, plan, ["title"])
    assert (blockers == []) is opens, blockers
