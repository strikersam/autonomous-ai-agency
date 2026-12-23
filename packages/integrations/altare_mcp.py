"""packages/integrations/altare_mcp.py — Altare platform access over MCP.

The backend runs on Altare. A deploy that fails there never becomes a running
process, so nothing in this process's own logs says so: Altare keeps the previous
version serving and records the failure on its side. This is the client for that
view, the counterpart of ``packages/integrations/render_mcp.py``.

Transport
---------
Altare ships its MCP server only as ``altr mcp`` (JSON-RPC over stdin/stdout).
Each call here starts one, asks one question and ends it, so there is no session
to expire. Altare runs the app straight from the repo, not from our Dockerfiles, so
the CLI cannot be baked into an image: when ``altr`` is not on PATH, a pinned
version is downloaded once and its SHA-256 checked before it is ever run.

Safety
------
``READ_TOOLS`` is an allow-list, not "whatever Altare marks read-only". Altare's
``server_read_file`` is annotated read-only and can read the server's environment
file, i.e. every secret of the deployment. A tool that is not listed is refused
here, before a process is started. No tool that changes anything is listed.

The child process gets our token as ``ALTARE_TOKEN``, the name ``altr`` reads, and
nothing else from this environment.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import platform
import shutil
import tempfile
from pathlib import Path
from typing import Any

import httpx

from agent.mcp_client import MCP_PROTOCOL_VERSION, MCPUnavailableError, scrub_text
from packages.config import settings
from packages.security.redact import redact_secrets
from packages.task_dirs import TaskDir

log = logging.getLogger("qwen-proxy")

ALTR_VERSION = "0.8.1"
# https://altare.gg/downloads/altr/0.8.1/SHA256SUMS
ALTR_SHA256: dict[str, str] = {
    "linux-amd64": "0e49491a01d6d9295ddb545b0396b02ae513f99174a65d536a64558b681818b4",
    "linux-arm64": "9ab14d530573d464ab09038df6929be093b80af7482d5c75ffd84897f96b0bd7",
    "darwin-amd64": "fc78eae16a19bac2fcb1f94c0cd2f0d542d4952e79048f37b48c0826802c919b",
    "darwin-arm64": "a8944c06998ef2f75e4d55a9c4ff9eb03d04a6139677ab488fd9703cfc9c1030",
}

READ_TOOLS: frozenset[str] = frozenset(
    {
        "servers_list", "server_info",
        "app_deploys", "app_logs", "app_env_list", "app_domains",
        "databases_list", "database_info",
        "ai_status", "ai_usage", "ai_alerts",
    }
)

CALL_TIMEOUT_SECONDS: float = 30.0
# One JSON-RPC reply is one line; 1000 log lines do not fit asyncio's 64 KiB default.
_MAX_LINE_BYTES = 8 * 1024 * 1024


class AltareToolBlockedError(RuntimeError):
    """Raised when a tool outside ``READ_TOOLS`` is requested."""


def _target() -> str:
    machine = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
    return f"{platform.system().lower()}-{machine.get(platform.machine().lower(), 'unknown')}"


def _install(path: Path, content: bytes) -> None:
    """Write the binary beside its final name, then rename it into place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.chmod(tmp, 0o700)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _matches(path: Path, digest: str) -> bool:
    return path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest


async def ensure_cli() -> str:
    """Path of a usable ``altr``: the one on PATH, else the pinned download."""
    found = shutil.which("altr")
    if found:
        return found
    target = _target()
    digest = ALTR_SHA256.get(target)
    if digest is None:
        raise MCPUnavailableError(f"no altr build for {target}")
    path = (Path(settings.sqlite_db_path).parent / "bin" / f"altr-{ALTR_VERSION}").resolve()
    url = f"https://altare.gg/downloads/altr/{ALTR_VERSION}/altr-{target}"
    try:
        if await asyncio.to_thread(_matches, path, digest):
            return str(path)
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.get(url)
            response.raise_for_status()
        if hashlib.sha256(response.content).hexdigest() != digest:
            raise MCPUnavailableError("altr download did not match its pinned checksum")
        await asyncio.to_thread(_install, path, response.content)
    except (httpx.HTTPError, OSError) as exc:
        raise MCPUnavailableError(f"altr could not be installed: {type(exc).__name__}") from exc
    log.info("Altare MCP: installed altr %s", ALTR_VERSION)
    return str(path)


class AltareMCPClient:
    """Read-only facade over ``altr mcp``. Raises ``MCPUnavailableError`` on failure."""

    def __init__(self, token: str | None = None, timeout: float = CALL_TIMEOUT_SECONDS) -> None:
        self._token = token
        self._timeout = timeout
        self._install_lock = asyncio.Lock()

    @property
    def token(self) -> str:
        return self._token if self._token is not None else settings.altare_token

    @property
    def is_configured(self) -> bool:
        """True when there is a token to sign in with."""
        return bool(self.token)

    def _child_env(self, home: str) -> dict[str, str]:
        # A private HOME, so a developer's own `altr login` is never picked up.
        return {"HOME": home, "PATH": "/usr/local/bin:/usr/bin:/bin", "ALTARE_TOKEN": self.token}

    async def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Run one JSON-RPC request in its own ``altr mcp`` process."""
        if not self.is_configured:
            raise MCPUnavailableError("AGENCY_ALTARE_TOKEN is not set")
        async with self._install_lock:
            cli = await ensure_cli()
        with TaskDir("llm-task-altr-") as home:
            try:
                proc = await asyncio.create_subprocess_exec(
                    cli, "mcp",
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=self._child_env(home), cwd=home, limit=_MAX_LINE_BYTES,
                )
            except OSError as exc:
                raise MCPUnavailableError(f"altr could not start: {type(exc).__name__}") from exc
            try:
                reply = await asyncio.wait_for(_exchange(proc, method, params), self._timeout)
            except asyncio.TimeoutError:
                raise MCPUnavailableError(f"altr mcp timed out after {self._timeout:.0f}s") from None
            except (OSError, ValueError) as exc:
                raise MCPUnavailableError(f"altr mcp failed: {type(exc).__name__}") from exc
            finally:
                if proc.returncode is None:
                    proc.kill()
                await proc.wait()
        if "error" in reply:
            raise MCPUnavailableError(scrub_text(str(reply["error"]), self.token)[:300])
        result = reply.get("result") or {}
        if not isinstance(result, dict):
            raise MCPUnavailableError("altr mcp sent a malformed result")
        return result

    async def list_tools(self) -> list[dict[str, Any]]:
        """The allow-listed tools, annotated the way our read-only check expects.

        MCP gives ``destructiveHint`` no meaning on a read-only tool, so Altare
        leaves it out; ``is_read_only_tool`` wants it spelled out.
        """
        tools = (await self._request("tools/list", {})).get("tools") or []
        return [
            {**t, "annotations": {**(t.get("annotations") or {}), "destructiveHint": False}}
            for t in tools
            if t.get("name") in READ_TOOLS and (t.get("annotations") or {}).get("readOnlyHint")
        ]

    async def call(self, tool: str, arguments: dict[str, Any] | None = None) -> Any:
        """Call one allow-listed tool and return its decoded, secret-redacted payload."""
        if tool not in READ_TOOLS:
            raise AltareToolBlockedError(f"Altare tool {tool!r} is not available to the agency")
        result = await self._request("tools/call", {"name": tool, "arguments": arguments or {}})
        blocks = result.get("content") or []
        text = "\n".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict))
        if result.get("isError"):
            raise MCPUnavailableError(scrub_text(text, self.token)[:300])
        try:
            return _redact(json.loads(text))
        except ValueError:
            return redact_secrets(text)

    async def health(self) -> dict[str, Any]:
        """Reachability as a status object. Never raises.

        Signs in for real: ``tools/list`` answers without any token.
        """
        if not self.is_configured:
            return {"configured": False, "reachable": False, "reason": "AGENCY_ALTARE_TOKEN is not set"}
        try:
            await self.call("servers_list")
            tools = await self.list_tools()
        except MCPUnavailableError as exc:
            return {"configured": True, "reachable": False, "reason": str(exc)}
        return {"configured": True, "reachable": True, "tool_count": len(tools)}

    async def watched_apps(self) -> dict[str, str]:
        """App id → name for the ops loop: ``AGENCY_ALTARE_APPS``, else all the token can see."""
        pinned = [a.strip() for a in settings.altare_apps.split(",") if a.strip()]
        if pinned:
            return {app: app for app in pinned}
        payload = await self.call("servers_list")
        servers = payload.get("servers") if isinstance(payload, dict) else None
        return {str(s["id"]): str(s.get("name") or s["id"]) for s in servers or [] if s.get("id")}

    async def deploys(self, app: str) -> list[dict[str, Any]]:
        """An app's recent deploys, newest first."""
        payload = await self.call("app_deploys", {"app": app})
        return list(payload.get("deployments") or []) if isinstance(payload, dict) else []

    async def logs(self, app: str, *, since: str, tail: int) -> list[str]:
        """An app's kept log lines, oldest first."""
        payload = await self.call("app_logs", {"app": app, "since": since, "tail": tail})
        lines = payload.get("lines") if isinstance(payload, dict) else None
        return [str(line.get("text", "")) for line in lines or []]


async def _exchange(
    proc: asyncio.subprocess.Process, method: str, params: dict[str, Any],
) -> dict[str, Any]:
    """Handshake, send one request, return the reply that carries its id."""
    assert proc.stdin is not None and proc.stdout is not None  # pipes, see _request
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "autonomous-ai-agency", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": method, "params": params},
    ]
    proc.stdin.write("".join(json.dumps(m) + "\n" for m in messages).encode())
    await proc.stdin.drain()
    while line := await proc.stdout.readline():
        reply = json.loads(line)
        if not isinstance(reply, dict):
            raise ValueError("altr mcp sent something other than JSON-RPC")
        if reply.get("id") == 2:
            return reply
    raise OSError("altr mcp closed its output")


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, dict):
        return {k: _redact(v) for k, v in value.items()}
    return value


_client: AltareMCPClient | None = None


def get_altare_mcp() -> AltareMCPClient:
    """Return the shared client."""
    global _client
    if _client is None:
        _client = AltareMCPClient()
    return _client
