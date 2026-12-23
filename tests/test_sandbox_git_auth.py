"""The git credentials file works with real git and never puts the token in a command."""
from __future__ import annotations

import asyncio
import base64
import http.server
import json
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from services import e2b_sandbox
from services import sandbox_git_auth as auth
from services.e2b_config import E2BConfig

TOKEN = "ghp_sekret"


@pytest.mark.parametrize("url,token,expected", [
    ("https://github.com/o/r", TOKEN, f"https://x-access-token:{TOKEN}@github.com"),
    ("https://github.com/o/r", "", ""),
    ("https://gitlab.com/o/r", TOKEN, ""),  # our GitHub token goes to GitHub only
    ("https://github.com.evil.test/o/r", TOKEN, ""),
    (f"https://{TOKEN}@github.com/o/r", "other", f"https://x-access-token:{TOKEN}@github.com"),
    ("https://me:pw@gitlab.com/o/r", TOKEN, "https://me:pw@gitlab.com"),
])
def test_credential_line(url, token, expected):
    assert auth._credential_line(url, token) == expected


class _LocalSandbox:
    """Runs commands on this machine, recording them."""

    def __init__(self) -> None:
        self.ran: list[str] = []
        self.paths: list[str] = []
        self.commands = SimpleNamespace(run=self._run)
        self.files = SimpleNamespace(write=self._write)

    async def _run(self, cmd: str, timeout: float = 60) -> int:
        self.ran.append(cmd)
        proc = await asyncio.create_subprocess_shell(
            cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL)
        return await asyncio.wait_for(proc.wait(), timeout)

    async def _write(self, path: str, data: str) -> None:
        self.paths.append(path)
        Path(path).write_text(data)


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
async def test_real_git_logs_in_from_the_file_which_is_then_removed(monkeypatch):
    logins: list[str] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            header = self.headers.get("Authorization", "")
            if header:
                logins.append(base64.b64decode(header.split()[1]).decode())
            self.send_response(403 if header else 401)
            self.send_header("WWW-Authenticate", 'Basic realm="git"')
            self.end_headers()

        def log_message(self, *_args) -> None: ...

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(auth, "_credential_line",
                        lambda *_: base.replace("//", f"//x-access-token:{TOKEN}@"))
    box = _LocalSandbox()
    try:
        async with auth.git_with_credentials(box, base, TOKEN) as git:
            await box.commands.run(f"{git} ls-remote {base}/o/r", timeout=20)
    finally:
        server.shutdown()
        server.server_close()
    assert logins == [f"x-access-token:{TOKEN}"]
    assert not any(TOKEN in cmd for cmd in box.ran)
    assert not Path(box.paths[0]).exists()


async def test_a_cancelled_write_does_not_leave_the_token_behind(tmp_path):
    left: dict[str, str] = {}

    async def slow_write(path: str, data: str) -> None:
        async def land() -> None:
            await asyncio.sleep(0.05)
            left[path] = data
        # The sandbox finishes a write it has received, whatever happens to the caller.
        await asyncio.shield(asyncio.create_task(land()))

    async def run(cmd: str, timeout: float = 60) -> None:
        left.pop(cmd.removeprefix("rm -f "), None)

    box = SimpleNamespace(files=SimpleNamespace(write=slow_write),
                          commands=SimpleNamespace(run=run))

    async def use() -> None:
        async with auth.git_with_credentials(box, "https://github.com/o/r", TOKEN):
            pass
    task = asyncio.create_task(use())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.1)
    assert left == {}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],  # nosec B603 B607
                   cwd=cwd, check=True, capture_output=True)


class _InWorkdir:
    """Runs commands locally from inside the working directory, as Hoody does."""

    def __init__(self, workdir: Path) -> None:
        self._workdir = workdir
        self.commands = self

    async def run(self, cmd: str, timeout: float = 60) -> SimpleNamespace:
        proc = await asyncio.create_subprocess_shell(
            cmd, cwd=self._workdir, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate()
        return SimpleNamespace(stdout=out.decode(), stderr=err.decode(), exit_code=proc.returncode)


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
async def test_clone_and_pr_checkout_work_when_commands_start_in_the_workdir(tmp_path, monkeypatch):
    """Every clone on Hoody failed: git ran in the directory the command had just deleted."""
    origin, workdir = tmp_path / "origin", tmp_path / "repo"
    origin.mkdir()
    workdir.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "a.txt").write_text("a")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "one")
    _git(origin, "checkout", "-q", "-b", "change")
    (origin / "b.txt").write_text("b")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "two")
    _git(origin, "update-ref", "refs/pull/7/head", "HEAD")
    _git(origin, "checkout", "-q", "main")
    for key in ("GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(e2b_sandbox, "SANDBOX_WORKDIR", str(workdir))
    session = e2b_sandbox.E2BSandboxSession(E2BConfig(api_key="k"))
    session._sandbox = box = _InWorkdir(workdir)

    url = f"file://{origin}"
    cloned = await session._clone_repo(box, {"repo_url": url, "branch": "main"})
    assert json.loads(cloned)["cloned"] and (workdir / "a.txt").read_text() == "a"
    checked_out = await session.checkout_pull_request(url, 7)
    assert checked_out["changed_files"] == ["b.txt"]
