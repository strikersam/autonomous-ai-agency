"""services/sandbox_push.py — push an agent's branch without a login ever entering its sandbox.

The agent controls everything in there: a git hook, a changed remote or a background process could read
the login while git uses it. So the sandbox only hands over its commits, as a git bundle. This server
adds them to an empty repository of its own and pushes from there, to the address the task cloned.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

from agent.branch_guard import repo_slug
from agent.empirical_verify import check_env
from agent.mcp_client import MCPUnavailableError
from agent.pr_gate import deploy_files
from packages.task_dirs import TaskDir
from runtimes.tracking import spawn_process
from services.sandbox_git_auth import split_credentials

log = logging.getLogger("qwen-proxy")

MAX_BUNDLE_BYTES = 20 * 1024 * 1024
_SIGNATURE = b"# v2 git bundle\n"  # git would follow any other file, such as a "gitdir:" link on this server
_BUNDLE = "/tmp/agency-push"  # nosec B108 - inside the sandbox
_SHA = re.compile(r"[0-9a-f]{40}")
_TIMEOUT_S = 120


@dataclass
class PushTarget:
    """Where a session may push: the repository of its first clone, which happens before the agent runs."""

    slug: str = ""
    token: str = field(default="", repr=False)
    base: str = ""  # the commit that clone stood on
    pushed: dict[str, str] = field(default_factory=dict)  # branch -> the commit this session put there

    @classmethod
    def of(cls, repo_url: str, token: str | None) -> PushTarget:
        """The target for a clone of *repo_url*; a login in the address wins over *token*."""
        clean, userinfo = split_credentials(repo_url)
        slug = repo_slug(clean) if clean.startswith("https://github.com/") else ""
        return cls(slug, token=unquote(userinfo.rpartition(":")[2]) or token or "")


def _address(slug: str) -> str:
    return f"https://github.com/{slug}.git"


def _env(token: str) -> dict[str, str]:
    """No secrets of this server, no user or system git settings; the login only as a header for GitHub."""
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        **check_env(), "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
    }


async def _git(root: str, env: dict[str, str], *args: str) -> str:
    """Run git in this server's own repository; its error text never holds the login."""
    proc = await spawn_process("git", *args, cwd=root, env=env, stdin=asyncio.subprocess.DEVNULL,
                               stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=_TIMEOUT_S)
    except BaseException as exc:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        if isinstance(exc, asyncio.TimeoutError):
            raise MCPUnavailableError("git push failed: timed out") from exc
        raise
    if proc.returncode:
        secret = env["GIT_CONFIG_VALUE_0"].rpartition(" ")[2]
        raise MCPUnavailableError(f"git push failed: {err.decode(errors='replace').replace(secret, '***').strip()[:500]}")
    return out.decode(errors="replace")


def _max_text() -> int:
    return MAX_BUNDLE_BYTES * 4 // 3 + 4


async def _bundle(session: Any, workdir: str, base: str, branch: str) -> bytes:
    """The commits of *branch* since *base*, read out of the sandbox."""
    made = await session._shell(
        f"rm -f {_BUNDLE} {_BUNDLE}.b64; git -C {workdir} bundle create {_BUNDLE} {base}..refs/heads/{branch} && "
        f"base64 -w0 {_BUNDLE} > {_BUNDLE}.b64 && stat -c %s {_BUNDLE}.b64", 60)
    if made["exit_code"]:
        raise MCPUnavailableError(f"git push failed: no new commits on '{branch}' could be read: "
                                  f"{made['stderr'].strip()[:300]}")
    size = made["stdout"].strip().rpartition("\n")[2]
    if not size.isdigit() or int(size) > _max_text():
        raise MCPUnavailableError("git push refused: the change is too large")
    text = await session._sandbox.files.read(f"{_BUNDLE}.b64")
    if len(text) > _max_text():  # the size above is only what the sandbox said
        raise MCPUnavailableError("git push refused: the change is too large")
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise MCPUnavailableError("git push failed: the commits could not be read") from exc
    if not data.startswith(_SIGNATURE):
        raise MCPUnavailableError("git push refused: the sandbox did not return a git bundle")
    return data


async def push(session: Any, workdir: str, target: PushTarget, branch: str) -> None:
    """Push *branch* (already checked by ``branch_refusal``) to *target*; raises when it was not pushed.

    A branch that exists already is refused unless this session put it there: it is someone else's work.
    """
    if not target.slug or not target.token:
        raise MCPUnavailableError("git push refused: this task was given no repository to push to")
    if not _SHA.fullmatch(target.base):
        raise MCPUnavailableError("git push refused: the commit this work started from is unknown")
    base, data = target.base, await _bundle(session, workdir, target.base, branch)
    env, address, ref = _env(target.token), _address(target.slug), f"refs/heads/{branch}"
    with TaskDir("llm-task-push-") as root:
        bundle = os.path.join(root, "work.bundle")
        await asyncio.to_thread(_write, bundle, data)
        await _git(root, env, "init", "-q", "--bare", "--template=", "repo.git")
        repo = os.path.join(root, "repo.git")
        await _git(repo, env, "fetch", "-q", "--no-tags", "--depth=1", address, base)
        await _git(repo, env, "fetch", "-q", "--no-tags", bundle, f"{ref}:{ref}")
        changed = await _git(repo, env, "diff", "--name-only", "--no-renames", "-z", base, ref)
        if hit := deploy_files([name for name in changed.split("\0") if name]):
            raise MCPUnavailableError("git push refused: CI and deploy files are left to a person: " + ", ".join(hit[:10]))
        commit = (await _git(repo, env, "rev-parse", ref)).strip()
        lease = f"--force-with-lease={ref}:{target.pushed.get(branch, '')}"
        await _git(repo, env, "push", "-q", lease, address, f"{ref}:{ref}")
        target.pushed[branch] = commit  # known before the push, so nothing can fail in between
    log.info("Pushed branch %s to %s", branch, target.slug)


def _write(path: str, data: bytes) -> None:
    with open(path, "wb") as handle:
        handle.write(data)
