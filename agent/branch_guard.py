"""agent/branch_guard.py — where an agent's own tools may write.

``agent/autonomy_gate.py`` protects ``main`` and ``master``. A connected repository may have any default
branch, a push that names no branch goes to the one checked out (the default one after a clone), and the
push in the sandbox never asked that gate. This is checked before every tool call, on top of the gate.
"""
from __future__ import annotations

import re
from typing import Any

from agent.autonomy_gate import is_protected_branch

_BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/+#@-]*")
_GITHUB = re.compile(r"(?:https://(?:[^/@\s]+@)?github\.com/|git@github\.com:)?([^/\s]+/[^/\s?#]+?)(?:\.git)?/?", re.I)
_BRANCH_ARG = {
    "git_push": "branch", "github_commit_changes": "branch_name", "github_create_branch": "branch_name",
    "github_open_pull_request": "head",
}
_REPO_ARG = {
    "clone_repo": "repo_url", "github_commit_changes": "repo_name", "github_create_branch": "repo_name",
    "github_open_pull_request": "repo_name", "github_comment_on_issue": "repo_name", "github_close_issue": "repo_name",
}


def is_plain_branch(name: str) -> bool:
    """Whether *name* is only a branch name: no option, no second target and nothing a shell would run."""
    return bool(_BRANCH.fullmatch(name))


def branch_refusal(branch: Any, *protected: str | None) -> str | None:
    """Why an agent may not write to *branch*, or None. Only a plain branch name is accepted."""
    name = str(branch or "").strip()
    if not is_plain_branch(name) or name.startswith(("refs/", "heads/")) or name.upper() == "HEAD":
        return "name the branch to write to, for example 'agent/my-change'"
    if is_protected_branch(name) or name.lower() in {p.lower() for p in protected if p}:
        return f"'{name}' is a protected branch; use a branch of your own, a person merges the pull request"
    return None


def repo_slug(repo: Any) -> str:
    """``owner/name`` in lower case for a GitHub address or name, else ``""``."""
    match = _GITHUB.fullmatch(str(repo or "").strip())
    return match.group(1).lower() if match else ""


def is_own_repo(repo_url: str | None) -> bool:
    """Whether a run works on the agency's own project, whose rules (changelogs, protected files) then apply.

    Also True when that is unknown: the stricter answer.
    """
    from agent.agency import _gh_repo

    own = repo_slug(_gh_repo())
    return not repo_url or not own or repo_slug(repo_url) == own


def tool_refusal(tool: str, args: dict[str, Any], *, repo_url: str | None, base_branch: str | None,
                 one_repo: bool) -> str | None:
    """The tool result for a write that is not allowed, or None. *one_repo*: a company's run, which may
    write only to that company's repository."""
    reason = None
    if tool in _BRANCH_ARG:
        reason = branch_refusal(args.get(_BRANCH_ARG[tool]), base_branch)
    if reason is None and one_repo and tool in _REPO_ARG:
        wanted = repo_slug(repo_url)
        if not wanted or repo_slug(args.get(_REPO_ARG[tool])) != wanted:
            reason = f"this task may only work on {wanted or 'its own repository'}"
    return f"[tool error: {tool} refused: {reason}]" if reason else None
