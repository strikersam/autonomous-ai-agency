"""mcp_server/server.py — MCP (Model Context Protocol) server.

Exposes workspace and GitHub tools via JSON-RPC 2.0 over HTTP.

Endpoints:
  GET  /health             — liveness probe
  POST /mcp                — JSON-RPC 2.0 dispatch (all MCP methods)

MCP methods implemented:
  initialize               — handshake, returns server info + capabilities
  tools/list               — list all available tools with input schemas
  tools/call               — call a tool by name with arguments
  skills/list, skills/get  — MCP Skills extension: harness/skills as skill:// resources
  resources/list, resources/read — read those skill files (see mcp_server/skills.py)

Tools exposed (heavy lifting, runs in Docker container):
  clone_repo               — git clone a GitHub repo into an isolated workspace
  read_file                — read a file from a workspace
  write_file               — write/overwrite a file in a workspace
  list_files               — list files in a workspace
  search_code              — grep-style search across workspace files
  run_command              — execute a shell command in the workspace
  git_status               — git status --short
  git_diff                 — git diff HEAD
  git_create_branch        — git checkout -b <branch>
  git_commit               — stage + commit changes
  git_push                 — push to remote
  delete_workspace         — tear down the workspace directory
"""
from __future__ import annotations

import hmac
import json
import logging
import os
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from mcp_server import governance, skills
from mcp_server.workspace import Workspace

log = logging.getLogger("mcp-server")

app = FastAPI(title="MCP Server", version="1.0.0")

# Handshake version returned by `initialize`. This is the newest spec
# revision whose features this server actually implements (structured
# content, MCP spec 2025-11-25) — NOT 2026-07-28, which replaces the
# stateful initialize/Mcp-Session-Id handshake this server still uses with a
# stateless core; adopting that is a breaking protocol change tracked
# separately (see CLAUDE.md rule 40). `tests/test_mcp_protocol_version.py`
# pins this against `agent.mcp_client.MCP_PROTOCOL_VERSION` so client and
# server can't drift apart again silently.
MCP_PROTOCOL_VERSION = "2025-11-25"

_SECRET_TOKEN: str | None = os.environ.get("MCP_SECRET_TOKEN") or None


def _check_auth(request: Request) -> None:
    """Raise 401 unless the request presents the configured MCP_SECRET_TOKEN.

    Fails closed: with no token configured every request is refused, because
    this app exposes shell execution and is mounted on the public backend port.
    """
    from fastapi import HTTPException
    auth = request.headers.get("Authorization", "")
    if (
        not _SECRET_TOKEN
        or not auth.startswith("Bearer ")
        or not hmac.compare_digest(auth[7:], _SECRET_TOKEN)
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")

# ── Tool registry ────────────────────────────────────────────────────────────

_TOOLS: list[dict[str, Any]] = [
    {
        "name": "clone_repo",
        "description": "Clone a GitHub repository into an isolated workspace. Returns workspace_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string", "description": "Unique ID for this workspace (alphanum/dash/underscore, ≤128 chars)"},
                "repo_url": {"type": "string", "description": "HTTPS URL of the repository"},
                "branch": {"type": "string", "default": "main", "description": "Branch to clone"},
            },
            "required": ["workspace_id", "repo_url"],
        },
    },
    {
        "name": "read_file",
        "description": "Read a file from a workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "path": {"type": "string", "description": "Relative path within the workspace"},
            },
            "required": ["workspace_id", "path"],
        },
    },
    {
        "name": "write_file",
        "description": "Write (create or overwrite) a file in a workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["workspace_id", "path", "content"],
        },
    },
    {
        "name": "list_files",
        "description": "List files in a workspace directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "sub": {"type": "string", "default": ".", "description": "Subdirectory to list (relative)"},
                "limit": {"type": "integer", "default": 200},
            },
            "required": ["workspace_id"],
        },
    },
    {
        "name": "search_code",
        "description": "Search for a string across all files in a workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 30},
            },
            "required": ["workspace_id", "query"],
        },
    },
    {
        "name": "run_command",
        "description": "Run a shell command in the workspace. Returns stdout, stderr, exit_code.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "cmd": {"type": "string"},
                "timeout": {"type": "integer", "default": 60},
            },
            "required": ["workspace_id", "cmd"],
        },
    },
    {
        "name": "git_status",
        "description": "Return `git status --short` for a workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
            },
            "required": ["workspace_id"],
        },
    },
    {
        "name": "git_diff",
        "description": "Return `git diff HEAD` for a workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
            },
            "required": ["workspace_id"],
        },
    },
    {
        "name": "git_create_branch",
        "description": "Create and checkout a new git branch in a workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "branch_name": {"type": "string"},
            },
            "required": ["workspace_id", "branch_name"],
        },
    },
    {
        "name": "git_commit",
        "description": "Stage all changes (or specific paths) and commit in a workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "message": {"type": "string"},
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Specific files to stage. Omit to stage all.",
                },
            },
            "required": ["workspace_id", "message"],
        },
    },
    {
        "name": "git_push",
        "description": "Push the current branch to remote origin.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "branch": {"type": "string", "description": "Branch name (uses current branch if omitted)"},
            },
            "required": ["workspace_id"],
        },
    },
    {
        "name": "delete_workspace",
        "description": "Delete a workspace directory and all its contents.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
            },
            "required": ["workspace_id"],
        },
    },
]

_TOOL_MAP = {t["name"]: t for t in _TOOLS}


# ── Tool handlers ────────────────────────────────────────────────────────────

async def _handle_tool(name: str, arguments: dict[str, Any]) -> Any:
    ws_id: str = arguments.get("workspace_id", "")
    ws = Workspace(ws_id)

    if name == "clone_repo":
        repo_url = str(arguments.get("repo_url", ""))
        branch = str(arguments.get("branch", "main"))
        return await ws.clone(repo_url, branch)

    if name == "read_file":
        return ws.read_file(str(arguments.get("path", "")))

    if name == "write_file":
        return ws.write_file(
            str(arguments.get("path", "")),
            str(arguments.get("content", "")),
        )

    if name == "list_files":
        return ws.list_files(
            str(arguments.get("sub", ".")),
            int(arguments.get("limit", 200)),
        )

    if name == "search_code":
        return ws.search_code(
            str(arguments.get("query", "")),
            int(arguments.get("limit", 30)),
        )

    if name == "run_command":
        return await ws.run_command(
            str(arguments.get("cmd", "")),
            int(arguments.get("timeout", 60)),
        )

    if name == "git_status":
        return await ws.status()

    if name == "git_diff":
        return await ws.diff()

    if name == "git_create_branch":
        return await ws.create_branch(str(arguments.get("branch_name", "")))

    if name == "git_commit":
        return await ws.commit(
            str(arguments.get("message", "agent commit")),
            arguments.get("paths"),
        )

    if name == "git_push":
        return await ws.push(arguments.get("branch"))

    if name == "delete_workspace":
        ws.delete()
        return {"deleted": True, "workspace_id": ws_id}

    raise ValueError(f"Unknown tool: {name!r}")


# ── JSON-RPC helpers ─────────────────────────────────────────────────────────

def _ok(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _loopback_only() -> bool:
    """Read the live ``MCP_LOOPBACK_ONLY`` control; default on, fail closed."""
    try:
        from packages.config import settings

        return bool(getattr(settings, "mcp_loopback_only", True))
    except Exception:  # noqa: BLE001 - unreadable control keeps the guard on
        log.warning("MCP_LOOPBACK_ONLY unreadable; refusing non-loopback callers", exc_info=True)
        return True


def _check_origin(request: Request) -> None:
    """Raise 403 for a non-loopback caller while ``MCP_LOOPBACK_ONLY`` is on.

    This app runs shell commands. Mounted on the public backend, a leaked
    bearer token alone would be remote code execution; requiring the caller
    to be this machine makes the token a second factor, not the only one.
    Uvicorn trusts X-Forwarded-For only from 127.0.0.1 by default, so an
    external client cannot spoof a loopback address through a header.
    """
    from fastapi import HTTPException

    if not _loopback_only():
        return
    host = request.client.host if request.client else ""
    if host not in _LOOPBACK_HOSTS:
        log.warning("MCP request refused from non-loopback client %s", host or "<unknown>")
        raise HTTPException(status_code=403, detail="Forbidden")


def _err(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


async def _skills_method(req_id: Any, method: str, params: dict[str, Any]) -> JSONResponse | None:
    """Answer a Skills-extension or resources method, or None if *method* is not one."""
    handlers = {
        "skills/list": skills.list_skills,
        "skills/get": lambda c: skills.get_skill(c, str(params.get("uri", ""))),
        "resources/list": skills.list_resources,
        "resources/read": lambda c: skills.read_resource(c, str(params.get("uri", ""))),
    }
    handler = handlers.get(method)
    if handler is None:
        return None
    try:
        return JSONResponse(_ok(req_id, handler(await skills.get_catalog())))
    except skills.SkillNotFound:
        return JSONResponse(_err(req_id, -32602, "Unknown skill or resource URI"))


# ── Endpoints ────────────────────────────────────────────────────────────────

@app.get("/health")
async def health() -> dict[str, Any]:
    # `governance` is reported here so an operator can tell a governed MCP
    # server from an ungoverned one without reading container logs — the same
    # reason /api/governance/status reports `isolation: none` rather than
    # hiding it. Names and modes only; never a secret.
    return {"status": "ok", "service": "mcp-server", "governance": governance.status()}


@app.post("/mcp")
async def mcp_dispatch(request: Request) -> JSONResponse:
    _check_origin(request)
    _check_auth(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(_err(None, -32700, "Parse error"), status_code=400)

    req_id = body.get("id")
    method = body.get("method", "")
    params = body.get("params", {})
    if not isinstance(params, dict):
        # A null/list/string `params` would otherwise raise in `.get()` below -> HTTP 500.
        params = {}

    log.debug("MCP %s id=%s", method, req_id)

    # ── initialize ───────────────────────────────────────────────────────
    if method == "initialize":
        capabilities: dict[str, Any] = {"tools": {"listChanged": False}}
        if (await skills.get_catalog()).skills:
            # Additive: clients that don't know the extension ignore both keys.
            capabilities["resources"] = {"listChanged": False}
            capabilities["extensions"] = {skills.EXTENSION_ID: {}}
        return JSONResponse(_ok(req_id, {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": capabilities,
            "serverInfo": {"name": "local-llm-mcp-server", "version": "1.0.0"},
        }))

    # ── notifications/initialized (no response needed) ───────────────────
    if method == "notifications/initialized":
        return JSONResponse({"jsonrpc": "2.0"}, status_code=204)

    # ── tools/list ───────────────────────────────────────────────────────
    if method == "tools/list":
        return JSONResponse(_ok(req_id, {"tools": _TOOLS}))

    # ── tools/call ───────────────────────────────────────────────────────
    if method == "tools/call":
        tool_name = params.get("name", "")
        arguments = params.get("arguments", {})
        if tool_name not in _TOOL_MAP:
            return JSONResponse(_err(req_id, -32601, f"Tool not found: {tool_name}"))

        # Governance (threat-model T11). This surface exposes clone/write/
        # run_command/git_push over HTTP — a strictly larger capability than
        # the in-process agent path, reachable by a shorter route — so it gets
        # the same policy evaluation and audit trail. Identity comes from the
        # caller's X-Agent-* headers; a caller that sends none lands on the
        # least-privileged default group. No-ops when the governance packages
        # are absent from the image (logged once at import).
        identity = governance.identity_from_headers(request.headers)
        allowed, denial, decision = governance.guard(identity, tool_name, arguments)
        if not allowed:
            governance.record(
                identity, tool_name, arguments, decision,
                status_text="blocked", error=denial,
            )
            # Returned as a tool result rather than a JSON-RPC error: the
            # caller already knows how to surface tool text to the model, and
            # naming the rule lets it pick a different action instead of
            # retrying the blocked one into a failure loop.
            return JSONResponse(_ok(req_id, {
                "content": [{"type": "text", "text": denial}],
                "isError": True,
            }))

        try:
            with governance.Timer() as timer:
                result = await _handle_tool(tool_name, arguments)
            text = result if isinstance(result, str) else json.dumps(result, default=str)
            governance.record(
                identity, tool_name, arguments, decision,
                status_text="ok", result=text[:1000], duration_ms=timer.ms,
            )
            return JSONResponse(_ok(req_id, {
                "content": [{"type": "text", "text": text}],
                "isError": False,
            }))
        except Exception as exc:
            # Log the full exception internally but never forward it to the caller:
            # exception messages may contain internal paths or stack-trace fragments.
            log.warning("tool %r failed: %s", tool_name, exc, exc_info=True)
            # The audit row keeps the real reason (scrubbed by the audit layer)
            # even though the caller only ever sees the generic text below.
            governance.record(
                identity, tool_name, arguments, decision,
                status_text="error", error=f"{type(exc).__name__}: {exc}",
            )
            return JSONResponse(_ok(req_id, {
                "content": [{"type": "text", "text": "[tool error: internal error — check server logs]"}],
                "isError": True,
            }))

    # ── skills/* and resources/* (read-only skill files) ─────────────────
    skills_response = await _skills_method(req_id, method, params)
    if skills_response is not None:
        return skills_response

    # ── unknown method ───────────────────────────────────────────────────
    return JSONResponse(_err(req_id, -32601, f"Method not found: {method}"))


# ── Entrypoint (docker run) ──────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    logging.basicConfig(level=logging.INFO)
    port = int(os.environ.get("PORT", "8008"))
    uvicorn.run("mcp_server.server:app", host="0.0.0.0", port=port, reload=False)  # nosec B104 — server bind to all interfaces is intentional
