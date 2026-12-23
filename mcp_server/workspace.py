"""mcp_server/workspace.py — Isolated workspace manager for the MCP server.

Each workspace is a directory under WORKSPACE_BASE keyed by workspace_id.
Git operations, file reads/writes, and command execution are scoped to the workspace.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Any

from packages.security.git_dirs import names_git_dir

log = logging.getLogger("mcp-server")

WORKSPACE_BASE = Path(os.environ.get("MCP_WORKSPACE_BASE", "/workspaces"))
_SAFE_ID = re.compile(r"^[a-zA-Z0-9_\-]{1,128}$")


# Names stripped from every child environment. The MCP app is also mounted
# inside the backend (/mcp-internal), so the parent environment holds the
# provider keys, MCP_SECRET_TOKEN, the GitHub token and DB connection strings;
# none of that belongs to an agent-chosen command or to a workspace git hook.
_SECRET_ENV_NAMES = frozenset({
    "MCP_SECRET_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", "GH_PAT", "API_KEYS",
    "MONGO_URL", "MONGO_URI", "REDIS_URL", "DATABASE_URL",
})
# A whole underscore-separated component (so TOKEN matches AWS_BEARER_TOKEN_BEDROCK
# but not AGENT_MAX_OUTPUT_TOKENS, and PAT matches GH_PAT but not PATH/MANPATH),
# any PASSWORD substring, or a trailing _KEY.
_SECRET_ENV_PATTERN = re.compile(
    r"(?:^|_)(?:TOKEN|SECRET|PAT|PASSWD|CREDENTIALS?|API_KEYS?)(?:_|$)|PASSWORD|_KEY$"
)
_GITHUB_HTTPS = "https://github.com/"


def _is_secret_env_name(name: str) -> bool:
    upper = name.upper()
    return upper in _SECRET_ENV_NAMES or bool(_SECRET_ENV_PATTERN.search(upper))


def _child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Parent environment minus credential-bearing variables, plus ``extra``."""
    env = {k: v for k, v in os.environ.items() if not _is_secret_env_name(k)}
    env.update(extra or {})
    return env


def _github_token() -> str | None:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None


def _basic_auth(token: str) -> str:
    return base64.b64encode(f"x-access-token:{token}".encode()).decode()


def _git_auth_env(token: str) -> dict[str, str]:
    """Hand git the token through environment config, never argv or .git/config.

    ``GIT_CONFIG_*`` entries are command-scope config: they outrank repo config,
    are scoped to github.com by the extraheader key, and vanish with the process.
    Hooks are disabled for the authenticated command so no workspace-controlled
    script runs with the credential in its environment.
    """
    try:
        base = int(os.environ.get("GIT_CONFIG_COUNT", "0") or 0)
    except ValueError:
        base = 0
    return {
        "GIT_CONFIG_COUNT": str(base + 2),
        f"GIT_CONFIG_KEY_{base}": f"http.{_GITHUB_HTTPS}.extraheader",
        f"GIT_CONFIG_VALUE_{base}": f"Authorization: Basic {_basic_auth(token)}",
        f"GIT_CONFIG_KEY_{base + 1}": "core.hooksPath",
        f"GIT_CONFIG_VALUE_{base + 1}": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }


def _scrub(text: str, token: str | None) -> str:
    """Remove the token and its Basic-auth encoding from git output."""
    if not token:
        return text
    return text.replace(token, "***").replace(_basic_auth(token), "***")


def _validate_workspace_id(ws_id: str) -> None:
    if not _SAFE_ID.match(ws_id):
        raise ValueError(f"Invalid workspace_id: {ws_id!r}")


def workspace_path(ws_id: str) -> Path:
    _validate_workspace_id(ws_id)
    return WORKSPACE_BASE / ws_id


def _safe_path(root: Path, rel: str) -> Path:
    """Resolve rel against root, reject path traversal and git's own folder."""
    # Resolve both root and target to the same canonical form (follows macOS
    # /var → /private/var symlinks) so relative_to() never mismatches.
    resolved_root = root.resolve()
    target = (resolved_root / rel).resolve()
    try:
        target.relative_to(resolved_root)
    except ValueError:
        raise ValueError(f"Path traversal rejected: {rel!r}")
    if names_git_dir(rel) or names_git_dir(str(target.relative_to(resolved_root))):
        raise ValueError(f"Path inside git's own folder rejected: {rel!r}")
    return target


async def _run(
    *args: str,
    cwd: Path,
    timeout: int = 120,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """Run a subprocess. Never uses shell=True; secrets are not inherited."""
    merged_env = _child_env(env)
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=merged_env,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise RuntimeError(f"Command timed out after {timeout}s: {args[0]}")
    return proc.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace")


class Workspace:
    """Manages a single isolated workspace directory."""

    def __init__(self, ws_id: str) -> None:
        _validate_workspace_id(ws_id)
        self.ws_id = ws_id
        self.root = workspace_path(ws_id)

    @property
    def _resolved_root(self) -> Path:
        """Canonical root path (follows macOS /var → /private/var symlinks)."""
        return self.root.resolve()

    def exists(self) -> bool:
        return self.root.is_dir()

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    # ── git operations ──────────────────────────────────────────────────

    async def clone(self, repo_url: str, branch: str = "main") -> dict[str, Any]:
        """Clone repo_url into this workspace, authenticating with the env token.

        The token goes to git only through the environment (see
        ``_git_auth_env``): the URL in argv and in .git/config stays clean.
        """
        self.ensure()
        token = _github_token()
        auth_env = _git_auth_env(token) if token and repo_url.startswith(_GITHUB_HTTPS) else None
        rc, out, err = await _run(
            "git", "clone", "--depth=20", "--branch", branch, repo_url, ".",
            cwd=self.root, env=auth_env,
        )
        if rc != 0:
            raise RuntimeError(f"git clone failed: {_scrub(err, token).strip()}")
        return {"cloned": True, "branch": branch, "workspace_id": self.ws_id}

    async def status(self) -> str:
        rc, out, err = await _run("git", "status", "--short", cwd=self.root)
        if rc != 0:
            raise RuntimeError(f"git status failed: {err.strip()}")
        return out

    async def diff(self) -> str:
        rc, out, err = await _run("git", "diff", "HEAD", cwd=self.root)
        if rc != 0:
            raise RuntimeError(f"git diff failed: {err.strip()}")
        return out

    async def create_branch(self, branch_name: str) -> dict[str, Any]:
        if not re.match(r"^[a-zA-Z0-9/_\-\.]{1,100}$", branch_name):
            raise ValueError(f"Invalid branch name: {branch_name!r}")
        rc, out, err = await _run("git", "checkout", "-b", branch_name, cwd=self.root)
        if rc != 0:
            raise RuntimeError(f"git checkout -b failed: {err.strip()}")
        return {"branch": branch_name, "created": True}

    async def commit(self, message: str, paths: list[str] | None = None) -> dict[str, Any]:
        if paths is not None:
            if not paths:
                raise ValueError("paths must be None (stage all) or a non-empty list of file paths")
            for p in paths:
                safe = _safe_path(self.root, p)
                rc, _, err = await _run("git", "add", str(safe.relative_to(self._resolved_root)), cwd=self.root)
                if rc != 0:
                    raise RuntimeError(f"git add failed for {p!r}: {err.strip()}")
        else:
            rc, _, err = await _run("git", "add", "-A", cwd=self.root)
            if rc != 0:
                raise RuntimeError(f"git add -A failed: {err.strip()}")
        rc, out, err = await _run("git", "commit", "-m", message, cwd=self.root)
        if rc != 0:
            raise RuntimeError(f"git commit failed: {err.strip()}")
        return {"committed": True, "message": message}

    async def push(self, branch: str | None = None) -> dict[str, Any]:
        """Push to origin, authenticating via the environment (never the URL)."""
        token = _github_token()
        auth_env = None
        if token:
            _rc, remote_url, _ = await _run("git", "remote", "get-url", "origin", cwd=self.root)
            if remote_url.strip().startswith(_GITHUB_HTTPS):
                auth_env = _git_auth_env(token)
        if branch:
            rc, out, err = await _run(
                "git", "push", "--set-upstream", "origin", branch,
                cwd=self.root, env=auth_env,
            )
        else:
            rc, out, err = await _run("git", "push", cwd=self.root, env=auth_env)
        if rc != 0:
            raise RuntimeError(f"git push failed: {_scrub(err, token).strip()}")
        return {"pushed": True}

    # ── file operations ─────────────────────────────────────────────────

    def read_file(self, path: str) -> str:
        if not path or not isinstance(path, str):
            raise ValueError("path must be a non-empty string")
        target = _safe_path(self.root, path)
        if not target.exists():
            raise FileNotFoundError(f"File not found: {path}")
        return target.read_text(encoding="utf-8", errors="replace")

    def write_file(self, path: str, content: str) -> dict[str, Any]:
        if not path or not isinstance(path, str):
            raise ValueError("path must be a non-empty string")
        target = _safe_path(self.root, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return {"written": True, "path": path}

    def list_files(self, sub: str = ".", limit: int = 200) -> list[str]:
        if not isinstance(sub, str):
            sub = "."
        base = _safe_path(self.root, sub)
        results = []
        resolved_root = self.root.resolve()
        for p in base.rglob("*"):
            if p.is_file() and ".git" not in p.parts:
                resolved_root = self.root.resolve()
                try:
                    results.append(str(p.resolve().relative_to(resolved_root)))
                except ValueError:
                    continue  # symlink points outside workspace
            if len(results) >= limit:
                break
        return sorted(results)

    def search_code(self, query: str, limit: int = 30) -> list[dict[str, Any]]:
        results = []
        for path in self._resolved_root.rglob("*"):
            if not path.is_file() or ".git" in path.parts:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for i, line in enumerate(text.splitlines(), 1):
                if query.lower() in line.lower():
                    results.append({
                        "file": str(path.relative_to(self._resolved_root)),
                        "line": i,
                        "text": line.rstrip(),
                    })
                    if len(results) >= limit:
                        return results
        return results

    # ── command execution ───────────────────────────────────────────────

    async def run_command(self, cmd: str, timeout: int = 60) -> dict[str, Any]:
        """Run a shell command inside the workspace via an explicit shell binary.

        The command inherits the server environment minus credential-bearing
        variables (``_is_secret_env_name``): PATH, HOME, locale and toolchain
        settings are kept, tokens, API keys, passwords and DB URLs are not.
        """
        if not cmd or not isinstance(cmd, str):
            raise ValueError("cmd must be a non-empty string")
        # Pick the platform shell: /bin/sh on Unix, ComSpec on Windows.
        # Pass cmd as a positional argument to SHELL -c so the shell string is
        # never interpolated by the Python subprocess layer (no shell=True).
        # Use ComSpec (full path) because create_subprocess_exec does not
        # resolve PATH or append .exe on Windows.
        shell = os.environ.get("ComSpec", "cmd.exe") if os.name == "nt" else "/bin/sh"
        shell_flag = "/c" if os.name == "nt" else "-c"
        proc = await asyncio.create_subprocess_exec(
            shell, shell_flag, cmd,
            cwd=str(self.root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_child_env(),
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            return {"stdout": "", "stderr": f"Timed out after {timeout}s", "exit_code": -1}
        return {
            "stdout": stdout.decode(errors="replace"),
            "stderr": stderr.decode(errors="replace"),
            "exit_code": proc.returncode,
        }

    # ── lifecycle ────────────────────────────────────────────────────────

    def delete(self) -> None:
        try:
            with os.scandir(WORKSPACE_BASE) as entries:
                for entry in entries:
                    if entry.name == self.ws_id and entry.is_dir(follow_symlinks=False):
                        # Retry loop to handle Windows file locks (git holds .git/
                        # handles briefly after clone; shutil.rmtree with
                        # ignore_errors=True can leave dirs behind on Windows).
                        import time as _time
                        for _ in range(3):
                            shutil.rmtree(entry.path, ignore_errors=True)
                            if not os.path.exists(entry.path):
                                break
                            _time.sleep(0.1)
                        break
        except OSError:
            pass
