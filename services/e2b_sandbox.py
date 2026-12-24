"""services/e2b_sandbox.py — E2B Firecracker micro-VM sandbox session.

Implements the same ``async def call_tool(name, arguments) -> str`` contract as
:class:`agent.mcp_client.MCPClient`, so an :class:`E2BSandboxSession` is a
drop-in replacement for ``runner._mcp``. Attaching it makes every
``write_file`` / ``read_file`` / ``run_command`` / ``apply_diff`` /
``search_code`` / ``list_files`` / ``clone_repo`` / ``git_commit`` /
``git_push`` execute inside a fresh E2B micro-VM (boot ≈150 ms, no local
Docker, clean per-session isolation) without touching ``agent/tools.py``.

**Data-flow model (post-fix)**: the sandbox has ONE working directory —
``/home/user/repo`` — shared by file ops, git ops, and command exec. This
ensures writes, reads, git diff, and pytest all agree on one location:

  * ``write_file`` / ``read_file`` / ``apply_diff`` resolve relative paths
    against ``SANDBOX_WORKDIR`` (``/home/user/repo``).
  * ``clone_repo`` clones INTO ``SANDBOX_WORKDIR``.
  * ``run_command`` cds into ``SANDBOX_WORKDIR`` before executing.
  * ``git_commit`` / ``git_push`` / ``git_diff`` run with ``-C repo``.
  * ``pytest`` runs from ``SANDBOX_WORKDIR``.

For the **agency/chat flow** (no company repo), the caller seeds the sandbox
from the host worktree via :func:`seed_from_worktree` before the run, then
extracts changed files back via :func:`extract_changes_to_worktree` after the
run. This makes the "writes go to sandbox, diffs escape to host" model real.

For the **company-repo flow**, :class:`runtimes.adapters.e2b.E2BAdapter`
clones the real repo into ``SANDBOX_WORKDIR`` and lands results via in-sandbox
``git_commit`` + ``git_push``.

When the SDK is missing, the sandbox is unreachable, or the quota is exhausted,
every call raises :class:`agent.mcp_client.MCPUnavailableError`, or for a task that must stay
off the host :class:`services.sandbox_loss.SandboxLost`. On the first,
``AgentRunner._dispatch_tool`` catches that and falls back to local
``WorkspaceTools``. So unavailability automatically degrades to today's
behaviour via the existing circuit-breaker pattern.

GitHub tokens reach git through :mod:`services.sandbox_git_auth`, never in a
command or in ``.git/config``.
"""
from __future__ import annotations

import asyncio
import base64
import inspect
import json as _json
import logging
import os
import time
from typing import Any

from agent.mcp_client import MCPFileNotFoundError, MCPUnavailableError
from packages.security.git_dirs import is_gits_own
from runtimes.adapters.workspace_baseline import is_protected
from services.e2b_config import (
    E2BConfig,
    e2b_enabled,
    is_e2b_sdk_importable,
    resolve_e2b_config,
    resolve_sandbox_configs,
)
from services import sandbox_loss
from services.sandbox_git_auth import git_with_credentials, split_credentials

log = logging.getLogger("qwen-proxy")

# ── The single sandbox working directory ─────────────────────────────────
# All file ops, git ops, and command exec share this directory so writes,
# reads, git diff, and pytest all agree on one location.
# E2B's default cwd is /home/user; we clone/seed into /home/user/repo and
# cd into it for every command.
SANDBOX_WORKDIR = "/home/user/repo"
# How often call_tool refreshes the sandbox lifetime (E2BSandboxSession._keepalive).
_KEEPALIVE_EVERY_S = 60.0
# A changed file larger than this is build output, not work: it stays in the sandbox.
_MAX_EXTRACT_BYTES = 5 * 1024 * 1024
_MAX_EXTRACT_TOTAL = 64 * 1024 * 1024


def _scrub_token(text: str, token: str | None) -> str:
    """Best-effort scrub of ``token`` from ``text``."""
    if not token:
        return text
    return text.replace(token, "***")


def _resolve_sandbox_path(path: str) -> str:
    """Resolve a relative path against ``SANDBOX_WORKDIR``.

    Absolute paths are returned as-is (the E2B SDK expects absolute or
    relative-to-cwd paths). Relative paths are joined to ``SANDBOX_WORKDIR``
    so writes and reads land in the same directory the clone/seed populated.
    """
    if not path:
        return SANDBOX_WORKDIR
    if path.startswith("/"):
        return path
    return os.path.join(SANDBOX_WORKDIR, path)



def _contained_host_path(root: str, rel: str) -> str | None:
    """Resolve *rel* under *root*; None if it escapes it or targets ``.git`` or an existing secret.

    ``realpath`` also follows symlinks already in the worktree, so a link that
    points outside is refused as well.
    """
    if not rel or os.path.isabs(rel):
        return None
    target = os.path.realpath(os.path.join(root, rel))
    if not target.startswith(root + os.sep):
        return None
    if is_gits_own(root, rel):
        return None
    if os.path.lexists(target) and is_protected(root, os.path.join(root, rel)):
        return None
    return target


class E2BSandboxSession:
    """Wraps the E2B async SDK to look like an MCP client to ``AgentRunner``.

    Lifecycle:
      * ``await session.open()`` → ``AsyncSandbox.create(api_key=..., timeout=...)``
      * ``await session.call_tool(name, args)`` → file/command/git ops inside
        the sandbox
      * ``await session.close()`` → ``sandbox.kill()`` (idempotent)

    All public methods raise :class:`MCPUnavailableError` on SDK / network /
    quota failures so the caller (``AgentRunner._dispatch_tool``) falls back
    to local tools via the existing pattern.
    """

    # True: the run stops when this sandbox is lost, instead of going on on the host.
    required = False
    lost: str | None = None

    def __init__(self, config: E2BConfig | None = None) -> None:
        # An explicit config pins one provider; otherwise the configured chain.
        self._configs = [config] if config else resolve_sandbox_configs()
        if not self._configs:
            raise MCPUnavailableError("no sandbox provider key set; cannot open sandbox")
        self._config = self._configs[0]
        self._sandbox: Any = None  # e2b_code_interpreter.AsyncSandbox
        self._closed = False
        self._leak_watch: Any = None  # see services.sandbox_leak_trace
        self._last_keepalive = 0.0
        self._preview_hosts: dict[int, str] = {}
        # Track whether the working dir has been seeded (clone or seed_from_worktree).
        # Used by extract_changes_to_worktree to decide whether extraction is safe.
        self._seeded = False
        self._clone_url = ""  # as given to clone_repo; may carry a login that git_push reuses
        self._base_sha: str | None = None  # commit the agent's work starts from (judge diff base)

    @property
    def is_open(self) -> bool:
        return self._sandbox is not None and not self._closed

    async def open(self) -> "E2BSandboxSession":
        """Create the sandbox. Raises :class:`MCPUnavailableError` on failure.

        Tries each configured provider in order (``SANDBOX_PROVIDER``) and
        keeps the first sandbox that opens.
        """
        if self._sandbox is not None:
            return self
        if not is_e2b_sdk_importable():
            raise MCPUnavailableError("no sandbox provider SDK installed (e2b-code-interpreter / httpx)")
        from services.sandbox_providers import open_first_available

        try:
            self._sandbox, self._config = await open_first_available(self._configs)
        except Exception as exc:
            raise MCPUnavailableError(f"sandbox create failed: {exc}") from exc
        log.info("Sandbox opened on provider %s", self._config.provider)
        from services.sandbox_leak_trace import track_open
        self._leak_watch = track_open(self, self._config.provider, str(getattr(self._sandbox, "sandbox_id", "")))
        # Ensure the working directory exists.
        try:
            await self._sandbox.commands.run(f"mkdir -p {SANDBOX_WORKDIR}", timeout=10)
        except Exception:  # pragma: no cover - best-effort
            pass
        except BaseException:  # cancelled: the caller never gets this session to close it
            await asyncio.shield(self.close())
            raise
        return self

    async def close(self) -> None:
        """Kill the sandbox. Idempotent; never raises (best-effort cleanup)."""
        if self._closed:
            return
        self._closed = True
        from services.sandbox_leak_trace import mark_closed
        mark_closed(self._leak_watch)
        sb = self._sandbox
        self._sandbox = None
        if sb is None:
            return
        try:
            await sb.kill()
        except Exception as exc:  # pragma: no cover - best-effort
            log.debug("E2B sandbox kill failed (best-effort): %s", exc)

    # ── MCP-compatible call_tool seam ──────────────────────────────────────

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        """Route an MCP-style tool call into the E2B sandbox.

        Implements: ``write_file``, ``read_file``, ``run_command``,
        ``apply_diff``, ``search_code``, ``list_files``, ``file_index``,
        ``clone_repo``, ``git_commit``, ``git_push``, ``git_diff``.

        All file/read/edit ops resolve relative paths against
        ``SANDBOX_WORKDIR`` so writes, reads, git, and pytest agree.
        """
        if self.lost:
            raise sandbox_loss.SandboxLost(self.lost)
        if not self.is_open:
            raise MCPUnavailableError("E2B sandbox not open")
        sb = self._sandbox
        await self._keepalive(sb)
        try:
            answer = await self._route(sb, name, arguments)
        except MCPFileNotFoundError:
            raise
        except Exception as exc:
            if self.required:
                await self._stop_if_lost(exc)
                if name == "run_command" and arguments.get("cmd"):
                    return sandbox_loss.not_finished(exc)  # never run it on the host instead
            if isinstance(exc, MCPUnavailableError):
                raise
            raise MCPUnavailableError(f"E2B call_tool({name}) failed: {exc}") from exc
        if self.required and name == "run_command" and sandbox_loss.says_no_space(answer):
            await self._stop_if_lost(OSError(sandbox_loss.NO_SPACE))
        return answer

    async def _stop_if_lost(self, error: BaseException) -> None:
        """Raise :class:`SandboxLost` when *error* means this sandbox cannot be used any more."""
        self.lost = await sandbox_loss.reason_lost(self._sandbox, SANDBOX_WORKDIR, error)
        if self.lost:
            log.warning("Sandbox lost: %s", self.lost)
            raise sandbox_loss.SandboxLost(self.lost) from error

    async def _route(self, sb: Any, name: str, arguments: dict[str, Any]) -> str:
        if name == "write_file":
            return await self._write_file(sb, arguments)
        if name == "read_file":
            return await self._read_file(sb, arguments)
        if name == "run_command":
            return await self._run_command(sb, arguments)
        if name == "apply_diff":
            return await self._apply_diff(sb, arguments)
        if name == "search_code":
            return await self._search_code(sb, arguments)
        if name == "list_files":
            return await self._list_files(sb, arguments)
        if name == "file_index":
            return await self._file_index(sb, arguments)
        if name == "clone_repo":
            return await self._clone_repo(sb, arguments)
        if name == "git_commit":
            return await self._git_commit(sb, arguments)
        if name == "git_push":
            return await self._git_push(sb, arguments)
        if name == "git_diff":
            return await self._git_diff(sb, arguments)
        raise MCPUnavailableError(f"E2B sandbox does not implement tool: {name}")

    async def _keepalive(self, sb: Any) -> None:
        """Push the sandbox's expiry out while the agent is still using it.

        The lifetime set at create time is absolute; a run longer than it lost
        the sandbox mid-task. Refreshed at most once a minute; best-effort.
        """
        now = time.monotonic()
        if now - self._last_keepalive < _KEEPALIVE_EVERY_S:
            return
        self._last_keepalive = now
        try:
            await sb.set_timeout(self._config.timeout_sec)
        except Exception as exc:  # noqa: BLE001 - keepalive must never fail a call
            log.debug("E2B keepalive failed (best-effort): %s", exc)

    async def preview_url(self, port: int = 4173) -> str | None:
        """Serve the working directory over HTTP and return its public URL.

        Starts ``python3 -m http.server`` in the background on *port* (once per
        port) and returns ``https://<port>-<sandbox>.e2b.app`` so a browser
        outside the sandbox can open pages the agent changed. None on failure.
        """
        if not self.is_open:
            return None
        sb = self._sandbox
        if port not in self._preview_hosts:
            try:
                await sb.commands.run(
                    f"cd {SANDBOX_WORKDIR} && python3 -m http.server {int(port)} --bind 0.0.0.0",
                    background=True,
                    timeout=0,  # 0 = no limit; the SDK default (60s) would kill the server
                )
                await sb.commands.run(
                    f"for i in $(seq 1 20); do curl -s -o /dev/null http://127.0.0.1:{int(port)}/ && exit 0; sleep 0.25; done; exit 1",
                    timeout=15,
                )
                host = sb.get_host(int(port))
                if inspect.isawaitable(host):  # e.g. the Freestyle shim creates a preview rule
                    host = await host
                self._preview_hosts[port] = host
            except Exception as exc:  # noqa: BLE001 - preview is best-effort
                log.warning("E2B preview server failed to start: %s", exc)
                return None
        return f"https://{self._preview_hosts[port]}"

    # ── File ops (all resolve against SANDBOX_WORKDIR) ─────────────────────

    async def _write_file(self, sb: Any, args: dict[str, Any]) -> str:
        path = str(args.get("path", ""))
        content = str(args.get("content", ""))
        if not path:
            raise MCPUnavailableError("write_file: path is required")
        full_path = _resolve_sandbox_path(path)
        # Ensure parent dir exists.
        parent = os.path.dirname(full_path)
        if parent:
            await sb.commands.run(f"mkdir -p '{parent}'", timeout=10)
        await sb.files.write(full_path, content)
        return _json.dumps({"written": True, "path": path})

    async def _read_file(self, sb: Any, args: dict[str, Any]) -> str:
        path = str(args.get("path", ""))
        if not path:
            raise MCPUnavailableError("read_file: path is required")
        full_path = _resolve_sandbox_path(path)
        try:
            content = await sb.files.read(full_path)
        except Exception as exc:
            # E2B's FileNotFoundException (not SandboxNotFoundException): the file is absent.
            if isinstance(exc, FileNotFoundError) or type(exc).__name__ == "FileNotFoundException":
                raise MCPFileNotFoundError(f"read_file({path}): file not found") from exc
            raise MCPUnavailableError(f"read_file({path}) failed: {exc}") from exc
        if isinstance(content, bytes):
            content = content.decode("utf-8", errors="replace")
        return content

    # ── apply_diff: write new content to a file, return diff string ────────

    async def _apply_diff(self, sb: Any, args: dict[str, Any]) -> str:
        """Apply new content to a file inside the sandbox, return a diff.

        Mirrors ``agent/tools.py::WorkspaceTools.apply_diff``: reads the old
        content, writes the new content, and returns a unified diff string.
        All paths resolve against ``SANDBOX_WORKDIR``.
        """
        path = str(args.get("path", ""))
        new_content = str(args.get("new_content", args.get("content", "")))
        if not path:
            raise MCPUnavailableError("apply_diff: path is required")
        full_path = _resolve_sandbox_path(path)
        # Read old content (empty string if file doesn't exist).
        old_content = ""
        try:
            old_bytes = await sb.files.read(full_path)
            if isinstance(old_bytes, bytes):
                old_content = old_bytes.decode("utf-8", errors="replace")
            else:
                old_content = old_bytes
        except Exception:
            pass  # File doesn't exist yet — old_content stays ""
        # Write new content.
        parent = os.path.dirname(full_path)
        if parent:
            await sb.commands.run(f"mkdir -p '{parent}'", timeout=10)
        await sb.files.write(full_path, new_content)
        # Build unified diff.
        import difflib
        diff = "\n".join(
            difflib.unified_diff(
                old_content.splitlines(),
                new_content.splitlines(),
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
                lineterm="",
            )
        )
        return _json.dumps({"path": path, "diff": diff})

    # ── search_code / list_files / file_index ──────────────────────────────

    async def _search_code(self, sb: Any, args: dict[str, Any]) -> str:
        query = str(args.get("query", ""))
        limit = int(args.get("limit", 20))
        if not query:
            return _json.dumps([])
        # Use grep inside the sandbox working dir.
        cmd = (
            f"cd {SANDBOX_WORKDIR} && grep -rn --include='*.py' --include='*.js' "
            f"--include='*.ts' --include='*.jsx' --include='*.tsx' --include='*.md' "
            f"--include='*.yml' --include='*.yaml' --include='*.json' --include='*.txt' "
            f"-l '{query.replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}' . "
            f"2>/dev/null | head -{limit}"
        )
        try:
            result = await sb.commands.run(cmd, timeout=30)
        except Exception as exc:
            raise MCPUnavailableError(f"search_code failed: {exc}") from exc
        stdout = getattr(result, "stdout", "") or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        files = [line.strip() for line in stdout.strip().splitlines() if line.strip()]
        return _json.dumps(files)

    async def _list_files(self, sb: Any, args: dict[str, Any]) -> str:
        sub = str(args.get("path", "."))
        limit = int(args.get("limit", 200))
        base = _resolve_sandbox_path(sub)
        cmd = f"cd {base} && find . -type f -not -path './.git/*' | head -{limit}"
        try:
            result = await sb.commands.run(cmd, timeout=30)
        except Exception as exc:
            raise MCPUnavailableError(f"list_files failed: {exc}") from exc
        stdout = getattr(result, "stdout", "") or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        files = [line.strip().lstrip("./") for line in stdout.strip().splitlines() if line.strip()]
        return _json.dumps(files)

    async def _file_index(self, sb: Any, args: dict[str, Any]) -> str:
        sub = str(args.get("path", "."))
        max_entries = int(args.get("max_entries", 100))
        base = _resolve_sandbox_path(sub)
        cmd = (
            f"cd {base} && find . -type f -not -path './.git/*' "
            f"-printf '%p %s\\n' | head -{max_entries}"
        )
        try:
            result = await sb.commands.run(cmd, timeout=30)
        except Exception as exc:
            raise MCPUnavailableError(f"file_index failed: {exc}") from exc
        stdout = getattr(result, "stdout", "") or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        entries = []
        for line in stdout.strip().splitlines():
            parts = line.rsplit(" ", 1)
            if len(parts) == 2:
                entries.append({"path": parts[0].lstrip("./"), "size": int(parts[1]) if parts[1].isdigit() else 0})
            else:
                entries.append({"path": line.lstrip("./"), "size": 0})
        return _json.dumps(entries)

    # ── Command exec (cd into SANDBOX_WORKDIR) ─────────────────────────────

    async def _run_command(self, sb: Any, args: dict[str, Any]) -> str:
        cmd = str(args.get("cmd", ""))
        if not cmd:
            raise MCPUnavailableError("run_command: cmd is required")
        timeout = int(args.get("timeout", 120))
        # Cd into SANDBOX_WORKDIR so commands run in the same directory as
        # writes/reads/git/pytest.
        full_cmd = f"cd {SANDBOX_WORKDIR} && {cmd}"
        try:
            result = await sb.commands.run(full_cmd, timeout=timeout)
        except Exception as exc:
            # The SDK raises CommandExitException for a non-zero exit. That is
            # the command's answer (a failing test run), not a dead sandbox:
            # return it, so callers do not fall back to host tools.
            if getattr(exc, "exit_code", None) is None:
                raise MCPUnavailableError(f"run_command failed: {exc}") from exc
            result = exc
        stdout = getattr(result, "stdout", "") or ""
        stderr = getattr(result, "stderr", "") or ""
        exit_code = getattr(result, "exit_code", getattr(result, "returncode", 0))
        return _json.dumps({
            "stdout": stdout if isinstance(stdout, str) else stdout.decode(errors="replace"),
            "stderr": stderr if isinstance(stderr, str) else stderr.decode(errors="replace"),
            "exit_code": exit_code,
        })

    # ── Git ops (all use -C repo so they're independent of cwd) ───────────

    async def _clone_repo(self, sb: Any, args: dict[str, Any]) -> str:
        repo_url = str(args.get("repo_url", ""))
        branch = str(args.get("branch", "main"))
        if not repo_url:
            raise MCPUnavailableError("clone_repo: repo_url is required")
        token = (
            os.environ.get("GITHUB_TOKEN")
            or os.environ.get("GH_TOKEN")
            or args.get("github_token")
            or ""
        )
        clean_url, userinfo = split_credentials(repo_url)
        try:
            async with git_with_credentials(sb, repo_url, token) as git:
                # Remove stale content first, from outside it: commands may start in
                # SANDBOX_WORKDIR, and git refuses to run in a deleted directory.
                result = await sb.commands.run(
                    f"cd / && rm -rf {SANDBOX_WORKDIR} && mkdir -p {SANDBOX_WORKDIR} && "
                    f"{git} clone --depth=20 --branch {branch} {clean_url} {SANDBOX_WORKDIR}",
                    timeout=120,
                )
        except Exception as exc:
            raise MCPUnavailableError(f"git clone failed: {_scrub_token(str(exc), userinfo or token)}") from exc
        stderr = getattr(result, "stderr", "") or getattr(result, "stdout", "") or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        if getattr(result, "exit_code", getattr(result, "returncode", 0)) != 0:
            raise MCPUnavailableError(
                f"git clone failed: {_scrub_token(stderr, token).strip()}"
            )
        self._seeded = True
        self._clone_url = repo_url
        await self._remember_base(sb)
        return _json.dumps({"cloned": True, "branch": branch})

    async def _remember_base(self, sb: Any) -> None:
        """Record HEAD right after seeding: the judge diffs the agent's work against it."""
        try:
            r = await sb.commands.run(f"git -C {SANDBOX_WORKDIR} rev-parse HEAD", timeout=10)
            sha = (getattr(r, "stdout", "") or "").strip()
            self._base_sha = sha if len(sha) == 40 and all(c in "0123456789abcdef" for c in sha) else None
        except Exception:  # pragma: no cover - best-effort; the diff falls back to HEAD
            self._base_sha = None

    async def checkout_pull_request(self, repo_url: str, number: int, token: str | None = None) -> dict[str, Any]:
        """Clone *repo_url* and check out pull request *number* for verification.

        Returns ``{changed_files, diff}`` against the default branch. The token
        is used for the clone and fetch only and never appears in a command. Raises :class:`MCPUnavailableError` on failure.
        """
        if not self.is_open:
            raise MCPUnavailableError("E2B sandbox not open")
        await self._keepalive(self._sandbox)
        clean_url, _ = split_credentials(repo_url)
        w, n = SANDBOX_WORKDIR, int(number)
        async with git_with_credentials(self._sandbox, repo_url, token) as git:
            out = await self._shell(
                f"cd / && rm -rf {w} && {git} clone -q --depth=50 {clean_url} {w} && cd {w} && "
                f"{git} fetch -q --depth=50 origin pull/{n}/head:verify-pr-{n} && "
                f"git checkout -q verify-pr-{n}", 180)
        if out["exit_code"] != 0:
            raise MCPUnavailableError(f"PR checkout failed: {_scrub_token(out['stderr'] or out['stdout'], token).strip()[:400]}")
        self._seeded = True
        base = f"$(git -C {w} merge-base origin/HEAD HEAD 2>/dev/null || git -C {w} rev-parse HEAD~1)"
        names = await self._shell(f"git -C {w} diff --name-only {base} HEAD", 30)
        diff = await self._shell(f"git -C {w} diff {base} HEAD | head -c 12000", 30)
        head = await self._shell(f"git -C {w} rev-parse HEAD", 30)
        files = [f.strip() for f in names["stdout"].splitlines() if f.strip()]
        return {"changed_files": files, "diff": diff["stdout"], "head_sha": head["stdout"].strip()}

    async def _shell(self, cmd: str, timeout: int) -> dict[str, Any]:
        """Run *cmd* and return its result whatever the exit code."""
        try:
            r = await self._sandbox.commands.run(cmd, timeout=timeout)
        except Exception as exc:
            if getattr(exc, "exit_code", None) is None:
                raise MCPUnavailableError(f"sandbox command failed: {exc}") from exc
            r = exc
        text = lambda v: (v.decode(errors="replace") if isinstance(v, bytes) else (v or ""))  # noqa: E731
        return {"stdout": text(getattr(r, "stdout", "")), "stderr": text(getattr(r, "stderr", "")),
                "exit_code": getattr(r, "exit_code", 0) or 0}

    async def _git_commit(self, sb: Any, args: dict[str, Any]) -> str:
        message = str(args.get("message", "agent commit"))
        paths = args.get("paths")
        if paths is None:
            try:
                await sb.commands.run(f"git -C {SANDBOX_WORKDIR} add -A", timeout=30)
            except Exception as exc:
                raise MCPUnavailableError(f"git add -A failed: {exc}") from exc
        else:
            for p in paths:
                try:
                    await sb.commands.run(f"git -C {SANDBOX_WORKDIR} add {p}", timeout=30)
                except Exception as exc:
                    raise MCPUnavailableError(f"git add {p} failed: {exc}") from exc
        safe_msg = message.replace("'", "'\\''")
        try:
            result = await sb.commands.run(
                f"git -C {SANDBOX_WORKDIR} commit -m '{safe_msg}'", timeout=30
            )
        except Exception as exc:
            raise MCPUnavailableError(f"git commit failed: {exc}") from exc
        if getattr(result, "exit_code", getattr(result, "returncode", 0)) != 0:
            stderr = getattr(result, "stderr", "") or getattr(result, "stdout", "") or ""
            if isinstance(stderr, bytes):
                stderr = stderr.decode(errors="replace")
            raise MCPUnavailableError(f"git commit failed: {stderr.strip()}")
        return _json.dumps({"committed": True, "message": message})

    async def _git_push(self, sb: Any, args: dict[str, Any]) -> str:
        branch = args.get("branch")
        token = (
            os.environ.get("GITHUB_TOKEN")
            or os.environ.get("GH_TOKEN")
            or args.get("github_token")
            or ""
        )
        try:
            remote_result = await sb.commands.run(
                f"git -C {SANDBOX_WORKDIR} remote get-url origin", timeout=10
            )
        except Exception as exc:
            raise MCPUnavailableError(f"git remote get-url failed: {exc}") from exc
        remote_url = (getattr(remote_result, "stdout", "") or "").strip()
        if isinstance(remote_url, bytes):
            remote_url = remote_url.decode(errors="replace")
        if split_credentials(self._clone_url)[0] == remote_url:
            remote_url = self._clone_url
        target = f"push --set-upstream origin {branch}" if branch else "push"
        try:
            async with git_with_credentials(sb, remote_url, token) as git:
                result = await sb.commands.run(f"{git} -C {SANDBOX_WORKDIR} {target}", timeout=60)
        except Exception as exc:
            raise MCPUnavailableError(f"git push failed: {_scrub_token(str(exc), token)}") from exc
        rc = getattr(result, "exit_code", getattr(result, "returncode", 0))
        stderr = getattr(result, "stderr", "") or getattr(result, "stdout", "") or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        if rc != 0:
            raise MCPUnavailableError(
                f"git push failed: {_scrub_token(stderr, token).strip()}"
            )
        return _json.dumps({"pushed": True})

    async def _git_diff(self, sb: Any, args: dict[str, Any]) -> str:
        try:
            result = await sb.commands.run(
                f"git -C {SANDBOX_WORKDIR} diff HEAD", timeout=30
            )
        except Exception as exc:
            raise MCPUnavailableError(f"git diff failed: {exc}") from exc
        stdout = getattr(result, "stdout", "") or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        return stdout

    # ── Seed / extract (agency/chat flow) ─────────────────────────────────

    async def seed_from_worktree(self, worktree_path: str) -> bool:
        """Seed the sandbox from a host worktree by packing tracked files.

        Creates a tar of the git-tracked files in ``worktree_path``, writes
        it to the sandbox, and extracts it into ``SANDBOX_WORKDIR``. After
        this call, the agent can read, edit, and run commands against the
        same files it would have had access to in the host worktree.

        Returns ``True`` on success, ``False`` on failure (best-effort —
        the caller proceeds with an empty sandbox and the agent falls back
        to its own knowledge).
        """
        if not self.is_open:
            return False
        import asyncio
        try:
            # Listing and packing are blocking (git, filesystem, gzip): keep
            # them off the event loop. A non-git workspace is walked instead.
            from services.sandbox_seed import pack_seed
            tar_bytes, file_count = await asyncio.to_thread(pack_seed, worktree_path)
            if not tar_bytes:
                log.warning("E2B seed: nothing to seed from %s", worktree_path)
                return False

            # Write the tar to the sandbox.
            # The E2B SDK's files.write accepts bytes.
            await self._sandbox.files.write("/tmp/seed.tar.gz", tar_bytes)  # nosec B108 — sandbox-internal path

            # Extract in the sandbox.
            extract_cmd = (
                f"rm -rf {SANDBOX_WORKDIR} && mkdir -p {SANDBOX_WORKDIR} && "
                f"tar xzf /tmp/seed.tar.gz -C {SANDBOX_WORKDIR} && "
                f"rm -f /tmp/seed.tar.gz"
            )
            result = await self._sandbox.commands.run(extract_cmd, timeout=120)
            rc = getattr(result, "exit_code", getattr(result, "returncode", 0))
            if rc != 0:
                stderr = getattr(result, "stderr", "") or ""
                if isinstance(stderr, bytes):
                    stderr = stderr.decode(errors="replace")
                log.warning("E2B seed: tar extract failed: %s", stderr.strip())
                if self.required:
                    await self._stop_if_lost(OSError(stderr))
                return False

            # If the worktree is a git repo, init a git repo in the sandbox
            # too so git diff / git commit work for change extraction.
            try:
                # Forced: a tracked file that .gitignore also names is part of the seed,
                # and an edit to it must show up as a change.
                await self._sandbox.commands.run(
                    f"cd {SANDBOX_WORKDIR} && git init && git add -A -f && "
                    f"git -c user.email='agent@e2b' -c user.name='E2B Agent' "
                    f"commit -m 'seed' --allow-empty",
                    timeout=30,
                )
            except Exception:  # pragma: no cover - best-effort
                pass

            self._seeded = True
            await self._remember_base(self._sandbox)
            log.info("E2B sandbox seeded from %s (%d files)", worktree_path, file_count)
            return True
        except Exception as exc:
            log.warning("E2B seed_from_worktree failed: %s", exc)
            if self.required:
                await self._stop_if_lost(exc)
            return False

    async def extract_changes_to_worktree(self, worktree_path: str) -> list[str]:
        """Extract changed files from the sandbox back to the host worktree.

        After the agent run, this reads the list of files changed in the
        sandbox (via ``git diff --name-only HEAD``) and writes each one back
        to the host worktree. This makes the "writes go to sandbox, diffs
        escape to host" model real — the existing changed_files collection
        and auto-commit in internal_agent.py work unchanged.

        Returns the list of changed file paths (relative to the worktree).
        """
        if not self.is_open:
            return []
        try:
            # Get the list of changed files.
            if self._seeded:
                # Sandbox was seeded → git diff works.
                # Modified and new (untracked, not ignored) files: `git diff HEAD`
                # alone misses every file the agent created.
                result = await self._sandbox.commands.run(
                    f"git -C {SANDBOX_WORKDIR} ls-files --modified --others --exclude-standard",
                    timeout=30,
                )
                stdout = getattr(result, "stdout", "") or ""
                if isinstance(stdout, bytes):
                    stdout = stdout.decode(errors="replace")
                changed = sorted({l.strip() for l in stdout.strip().splitlines() if l.strip()})
            else:
                # No git baseline → find all files (everything is "changed").
                result = await self._sandbox.commands.run(
                    f"cd {SANDBOX_WORKDIR} && find . -type f -not -path './.git/*' "
                    f"-printf '%p\\n'",
                    timeout=30,
                )
                stdout = getattr(result, "stdout", "") or ""
                if isinstance(stdout, bytes):
                    stdout = stdout.decode(errors="replace")
                changed = [l.strip().lstrip("./") for l in stdout.strip().splitlines() if l.strip()]

            # Read each changed file from the sandbox and write it to the host.
            # The file list is sandbox output, i.e. model-influenced: every path
            # must resolve inside the worktree before the host writes it.
            root = os.path.realpath(worktree_path)
            written: list[str] = []
            too_big = await self._too_big(changed)
            for f in changed:
                if f in too_big:
                    log.warning("E2B extract: left %r in the sandbox: too large for a change", f)
                    continue
                host_path = _contained_host_path(root, f)
                if host_path is None:
                    log.warning("E2B extract: refused path outside worktree or protected: %r", f)
                    continue
                try:
                    full_sandbox_path = os.path.join(SANDBOX_WORKDIR, f)
                    content = await self._sandbox.files.read(full_sandbox_path)
                    if isinstance(content, bytes):
                        content = content.decode("utf-8", errors="replace")
                    os.makedirs(os.path.dirname(host_path), exist_ok=True)
                    with open(host_path, "w", encoding="utf-8") as fh:
                        fh.write(content)
                    written.append(f)
                except Exception as exc:
                    log.debug("E2B extract: skip %s (%s)", f, exc)
                    if self.required and not isinstance(exc, FileNotFoundError):
                        await self._stop_if_lost(exc)

            log.info("E2B extract: %d changed files written back to %s",
                     len(written), worktree_path)
            return written
        except Exception as exc:
            log.warning("E2B extract_changes_to_worktree failed: %s", exc)
            if self.required:
                await self._stop_if_lost(exc)
            return []

    async def _too_big(self, paths: list[str]) -> set[str]:
        """The files of *paths* that would not fit the host's disk budget; empty when unknown."""
        sizes: dict[str, int] = {}
        if paths:
            listed = await self._sandbox.commands.run(
                f"cd {SANDBOX_WORKDIR} && git ls-files --modified --others --exclude-standard -z "
                "| xargs -0 -r stat -c '%s %n' 2>/dev/null || true", timeout=30)
            for line in str(getattr(listed, "stdout", "") or "").splitlines():
                size, _, name = line.partition(" ")
                if size.isdigit():
                    sizes[name] = int(size)
        big, total = set(), 0
        for path in sorted(paths, key=lambda p: sizes.get(p, 0)):
            total += sizes.get(path, 0)
            if sizes.get(path, 0) > _MAX_EXTRACT_BYTES or total > _MAX_EXTRACT_TOTAL:
                big.add(path)
        return big


async def maybe_attach_e2b(
    runner: Any, spec_or_ctx: Any = None, required: bool = False,
) -> E2BSandboxSession | None:
    """Open an E2B session and attach it as ``runner._mcp``.

    Single wiring line for both the chat code-edit path and the task-execution
    path. Caller closes the returned session in a ``finally`` block.

    Args:
        runner: an :class:`agent.loop.AgentRunner` (or any object exposing
            ``_mcp``). When E2B is unavailable or the SDK is missing, this is
            a no-op and ``runner._mcp`` is left untouched.
        spec_or_ctx: optional :class:`runtimes.base.TaskSpec` or context dict;
            currently unused (kept for forward-compat).
        required: raise :class:`~services.sandbox_loss.SandboxLost` instead of
            returning ``None``, now and when the sandbox is lost later on.

    Returns:
        The opened :class:`E2BSandboxSession` (caller closes it), or ``None``
        when E2B is disabled / unavailable / unconfigured.
    """
    if not e2b_enabled():
        return None
    if not is_e2b_sdk_importable():
        if required:
            raise sandbox_loss.SandboxLost("the sandbox provider's SDK is not installed")
        log.debug("E2B enabled but e2b-code-interpreter SDK not installed; skipping attach")
        return None
    config = resolve_e2b_config()
    if config is None:
        return None
    from runtimes.quarantine import E2B_RUNTIME_ID, is_e2b_account_refusal, quarantine, quarantined

    refused = quarantined(E2B_RUNTIME_ID)
    if refused and not required:  # E2B's own account says nothing about the other providers
        log.info("E2B quarantined (%s); using local tools", refused)
        return None
    # No explicit config: the session walks the whole provider chain, so one
    # refusing provider fails over to the next instead of ending the attach.
    session = E2BSandboxSession()
    session.required = required
    try:
        await session.open()
    except MCPUnavailableError as exc:
        if required:
            raise sandbox_loss.SandboxLost(f"no sandbox could be opened: {exc}") from exc
        if is_e2b_account_refusal(exc):
            quarantine(E2B_RUNTIME_ID, f"E2B account refused sandbox creation: {exc}")
        log.warning("E2B sandbox open failed; falling back to local tools: %s", exc)
        return None
    prior = runner._mcp
    runner._mcp = session
    session._prior_mcp = prior  # type: ignore[attr-defined]
    used = session._config
    log.info("Sandbox attached to runner (provider=%s, template=%s, timeout=%ds)",
             used.provider, used.template, used.timeout_sec)
    return session
