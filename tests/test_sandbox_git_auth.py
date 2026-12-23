"""The git credentials file works with real git and never puts the token in a command."""
from __future__ import annotations

import asyncio
import base64
import http.server
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from services import sandbox_git_auth as auth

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
