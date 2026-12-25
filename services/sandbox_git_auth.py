"""services/sandbox_git_auth.py — give git inside a sandbox a token without showing it.

A token in a clone URL is visible in the sandbox host's process list and in Docker's
event log, and stays in ``.git/config``. Here it travels as file content instead: git
reads it from a credentials file that exists only while the command runs.
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote

log = logging.getLogger("qwen-proxy")

_GITHUB = "https://github.com/"
_USERINFO = re.compile(r"^https://([^/@]+)@(.+)$")


def split_credentials(repo_url: str) -> tuple[str, str]:
    """Return ``(clean_url, userinfo)``; *userinfo* is ``""`` when the URL carries none."""
    match = _USERINFO.match(repo_url)
    return (f"https://{match[2]}", match[1]) if match else (repo_url, "")


def _credential_line(repo_url: str, token: str | None) -> str:
    """The git credential-store line for *repo_url*, or ``""`` when no login applies."""
    clean, userinfo = split_credentials(repo_url)
    if userinfo:
        if ":" not in userinfo:  # a bare token; GitHub wants it as the password
            userinfo = f"x-access-token:{userinfo}" if clean.startswith(_GITHUB) else f"{userinfo}:"
        return f"https://{userinfo}@{clean.removeprefix('https://').split('/', 1)[0]}"
    if token and clean.startswith(_GITHUB):
        return f"https://x-access-token:{quote(token, safe='')}@github.com"
    return ""


@asynccontextmanager
async def git_with_credentials(sandbox: Any, repo_url: str, token: str | None) -> AsyncIterator[str]:
    """Yield the ``git`` command prefix that can log in to *repo_url* in *sandbox*.

    A login in the URL wins over *token*, which is used for github.com only. The
    credentials file is removed on exit, also after a failure or cancellation.
    """
    line = _credential_line(repo_url, token)
    if not line:
        yield "git"
        return
    path = f"/tmp/.agency-git-{uuid.uuid4().hex}"  # nosec B108 - random name, inside the sandbox
    writing = asyncio.ensure_future(sandbox.files.write(path, line + "\n"))
    try:
        await asyncio.shield(writing)
        # The empty helper first drops any configured one, so nothing else stores the token.
        yield f"git -c credential.helper= -c 'credential.helper=store --file={path}'"
    finally:
        # A cancelled write may still land: let it finish, or it would outlive the rm.
        await asyncio.wait([writing], timeout=10)
        try:
            await sandbox.commands.run(f"rm -f {path}", timeout=10)
        except Exception as exc:  # noqa: BLE001 - the sandbox itself is deleted after the task
            log.warning("Sandbox git credentials file was not removed: %s", type(exc).__name__)


async def merge_base(shell: Any, sandbox: Any, workdir: str, repo_url: str, number: int, token: str | None) -> str:
    """The commit pull request *number* started from, fetching all history when the short clone lacks it.

    Without it only the last commit could be compared, and earlier changes would go unseen.
    """
    find = f"git -C {workdir} merge-base origin/HEAD HEAD"
    out = await shell(find, 30)
    if out["exit_code"] != 0 or not out["stdout"].strip():
        async with git_with_credentials(sandbox, repo_url, token) as git:
            await shell(f"cd {workdir} && {git} fetch -q --unshallow origin '+refs/heads/*:refs/remotes/origin/*' "
                        f"pull/{number}/head", 180)
        out = await shell(find, 30)
    if out["exit_code"] != 0 or not out["stdout"].strip():
        raise RuntimeError("the commit this pull request started from could not be found")
    return out["stdout"].strip()
