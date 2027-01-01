"""The agent's GitHub write tools reach the GitHub API when the model calls them as the prompt describes."""
from __future__ import annotations

import inspect
import json
import re

import httpx
import pytest

from agent.loop import AgentRunner
from agent.prompts import build_tool_prompt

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


async def test_get_issue_tool_reads_the_issue(runner, monkeypatch):
    issue = {"number": 42, "title": "Broken", "state": "open", "labels": [{"name": "bug"}], "body": None,
             "html_url": "https://github.com/acme/shop/issues/42", "user": {"login": "someone"}}
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(f"{request.method} {request.url.path}")
        return httpx.Response(200, json=issue)

    monkeypatch.setattr("agent.github_tools.httpx.AsyncClient",
                        lambda **kwargs: _REAL_CLIENT(transport=httpx.MockTransport(answer), **kwargs))
    result = await runner._dispatch_tool("github_get_issue", {"repo_name": "acme/shop", "issue_number": "#42"})
    assert asked == ["GET /repos/acme/shop/issues/42"]
    assert result == {"number": 42, "title": "Broken", "state": "open", "labels": ["bug"], "body": "",
                      "url": "https://github.com/acme/shop/issues/42", "is_pull_request": False}


@pytest.mark.parametrize("args", [{"repo_name": "acme/shop", "issue_number": "../../other"}, {"repo_name": "acme/shop"},
                                  {"repo_name": "acme", "issue_number": 1},
                                  {"repo_name": "../..", "issue_number": 1}])
async def test_get_issue_refuses_what_is_no_issue(runner, api, args):
    with pytest.raises(ValueError):
        await runner._dispatch_tool("github_get_issue", args)
    assert api == []


def test_every_github_tool_in_the_prompt_is_connected():
    """An agent that calls a tool nobody handles loses a step to "Unsupported tool"."""
    prompt = build_tool_prompt(goal="g", step={"description": "d", "files": []}, observations=[], remaining_calls=3)
    offered = set(re.findall(r"^- (github_\w+)\(", "\n".join(m["content"] for m in prompt), re.MULTILINE))
    handled = set(re.findall(r'tool == "(github_\w+)"', inspect.getsource(AgentRunner._dispatch_tool_unguarded)))
    assert "github_get_issue" in offered and offered <= handled
