"""The agent's GitHub write tools reach the GitHub API when the model calls them as the prompt describes."""
from __future__ import annotations

import json

import httpx
import pytest

from agent.loop import AgentRunner

_REAL_CLIENT = httpx.AsyncClient
_DUMMY_TOKEN = "not-a-real-token"  # nosec B105 - every request is answered in memory


@pytest.fixture
def api(monkeypatch):
    """Record every GitHub API request and answer it in memory."""
    sent: list[tuple[str, str, dict | None]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        sent.append((request.method, request.url.path, body))
        if request.method == "GET":
            return httpx.Response(200, json={"object": {"sha": "abc123"}})
        return httpx.Response(201, json={"created": request.url.path})

    monkeypatch.setattr(
        "agent.github_tools.httpx.AsyncClient",
        lambda **kwargs: _REAL_CLIENT(transport=httpx.MockTransport(answer), **kwargs),
    )
    return sent


@pytest.fixture(params=[True, False], ids=["governed", "ungoverned"])
def runner(request, monkeypatch, tmp_path):
    monkeypatch.setattr("packages.governance.enforcement.governance_enabled", lambda: request.param)
    return AgentRunner(ollama_base="http://x", workspace_root=tmp_path, github_token=_DUMMY_TOKEN)


async def test_create_branch_tool_creates_the_branch(runner, api):
    result = await runner._dispatch_tool("github_create_branch", {
        "repo_name": "acme/shop", "branch_name": "agent/x", "base_branch": "develop",
    })

    assert result == {"created": "/repos/acme/shop/git/refs"}
    assert api == [
        ("GET", "/repos/acme/shop/git/refs/heads/develop", None),
        ("POST", "/repos/acme/shop/git/refs", {"ref": "refs/heads/agent/x", "sha": "abc123"}),
    ]


async def test_open_pull_request_tool_opens_the_pull_request(runner, api):
    result = await runner._dispatch_tool("github_open_pull_request", {
        "repo_name": "acme/shop", "title": "Fix it", "head": "agent/x", "base": "develop", "body": "Why",
    })

    assert result == {"created": "/repos/acme/shop/pulls"}
    assert api == [("POST", "/repos/acme/shop/pulls", {
        "title": "Fix it", "head": "agent/x", "base": "develop", "body": "Why",
    })]


@pytest.mark.parametrize("branch", ["main", "develop", "refs/heads/main", ""])
@pytest.mark.parametrize("tool,arg", [("github_create_branch", "branch_name"), ("github_open_pull_request", "head")])
async def test_a_protected_or_unclear_branch_is_refused(runner, api, tool, arg, branch):
    runner.base_branch = "develop"

    result = await runner._dispatch_tool(tool, {"repo_name": "acme/shop", "title": "Fix it", arg: branch})

    assert "refused" in result
    assert api == []


async def test_a_base_branch_cannot_point_at_another_repository(runner, api):
    with pytest.raises(ValueError, match="Invalid branch name"):
        await runner._dispatch_tool("github_create_branch", {
            "repo_name": "acme/shop", "branch_name": "agent/x",
            "base_branch": "../../../../../other/private/git/refs/heads/main",
        })

    assert api == []


@pytest.mark.parametrize("tool", ["github_create_branch", "github_open_pull_request"])
async def test_a_companys_run_still_cannot_reach_another_repository(runner, api, tool):
    runner.repo_url, runner.one_repo = "https://github.com/acme/shop", True

    result = await runner._dispatch_tool(tool, {
        "repo_name": "agency/own", "branch_name": "agent/x", "title": "Fix it", "head": "agent/x",
    })

    assert "refused" in result
    assert api == []
