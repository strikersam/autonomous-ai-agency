"""tests/test_altare_mcp.py — the agency's read-only view of its Altare deploys."""
from __future__ import annotations

import hashlib
import os
import sys
import time
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent import operational_incidents
from agent.code_mode_connectors import default_mcp_servers, is_read_only_tool
from agent.mcp_client import MCPUnavailableError
from packages.config import settings
from packages.integrations import altare_mcp, mcp_registry
from packages.integrations.altare_mcp import AltareMCPClient, AltareToolBlockedError
from services import altare_ops
from services.altare_ops import AltareOpsMonitor
from services.render_ops import STALLED_DEPLOY_SECONDS

pytestmark = pytest.mark.anyio

FAKE_TOKEN = "alt_test_token_value"

# A stand-in for `altr mcp`: real process, real pipes, no network.
_FAKE_ALTR = '''#!{python}
import json, os, sys, time
TOOLS = [
    {{"name": "app_deploys", "annotations": {{"readOnlyHint": True}}}},
    {{"name": "server_read_file", "annotations": {{"readOnlyHint": True}}}},
    {{"name": "app_deploy", "annotations": {{"readOnlyHint": False}}}},
]
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        continue
    out = {{"jsonrpc": "2.0", "id": m["id"], "result": {{}}}}
    if m["method"] == "tools/list":
        out["result"] = {{"tools": TOOLS}}
    elif m["method"] == "tools/call":
        name = m["params"]["name"]
        if name == "servers_list":
            body, bad = {{"servers": [{{"id": "a1", "name": "agency"}}], "env": sorted(os.environ)}}, False
        elif name == "app_logs":
            body, bad = {{"lines": [{{"text": "x" * 200000}}, {{"text": "api_key=sk-abcdefghijklmnopqrstuvwxyz123456"}}]}}, False
        elif name == "ai_usage":
            time.sleep(30)
        else:
            body, bad = "no server for " + os.environ["ALTARE_TOKEN"], True
        text = body if isinstance(body, str) else json.dumps(body)
        out["result"] = {{"content": [{{"type": "text", "text": text}}], "isError": bad}}
    print(json.dumps(out), flush=True)
'''


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def client(tmp_path, monkeypatch) -> AltareMCPClient:
    script = tmp_path / "altr"
    script.write_text(_FAKE_ALTR.format(python=sys.executable))
    script.chmod(0o755)
    monkeypatch.setattr(altare_mcp.shutil, "which", lambda _name: str(script))
    return AltareMCPClient(FAKE_TOKEN)


# ── client ───────────────────────────────────────────────────────────────────

async def test_unlisted_tool_is_refused_even_though_altare_calls_it_read_only(client, monkeypatch):
    async def _never(*_a: Any) -> dict[str, Any]:
        raise AssertionError("a blocked tool must not reach altr")

    monkeypatch.setattr(client, "_request", _never)
    for tool in ("server_read_file", "app_deploy", "server_power", "app_env_set", "kv_get"):
        with pytest.raises(AltareToolBlockedError):
            await client.call(tool, {})


async def test_agents_see_only_allowed_tools_and_can_call_them(client):
    tools = await client.list_tools()
    assert [t["name"] for t in tools] == ["app_deploys"]
    assert all(is_read_only_tool(t) for t in tools)


async def test_child_process_gets_the_token_and_no_other_secret(client, monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-should-not-leak")
    env = set((await client.call("servers_list"))["env"])
    assert "ALTARE_TOKEN" in env
    assert "NVIDIA_API_KEY" not in env


async def test_long_log_reply_is_read_and_secrets_are_redacted(client):
    lines = await client.logs("a1", since="30m", tail=10)
    assert len(lines) == 2
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in lines[1]


async def test_tool_error_never_echoes_the_token(client):
    with pytest.raises(MCPUnavailableError) as err:
        await client.call("app_deploys", {"app": "nope"})
    assert "no server for" in str(err.value)
    assert "alt_test_token_value" not in str(err.value)


async def test_token_cut_by_the_length_limit_is_still_masked(client, monkeypatch):
    long_error = "e" * 290 + "alt_test_token_value"
    replies = [
        {"error": {"message": "e" * 270 + "alt_test_token_value"}},
        {"result": {"isError": True, "content": [{"type": "text", "text": long_error}]}},
    ]

    async def _reply(*_a: Any) -> dict[str, Any]:
        return replies.pop()

    monkeypatch.setattr(altare_mcp, "_exchange", _reply)
    for _ in range(2):
        with pytest.raises(MCPUnavailableError) as err:
            await client.call("app_deploys", {})
        assert "alt_test" not in str(err.value)


@pytest.mark.parametrize("line", ["[1]", '{"id": 2, "result": [1]}'])
async def test_malformed_reply_is_unavailable_not_a_crash(client, monkeypatch, tmp_path, line):
    script = tmp_path / "odd"
    script.write_text(f"#!{sys.executable}\nprint({line!r}, flush=True)\ninput()\n")
    script.chmod(0o755)
    monkeypatch.setattr(altare_mcp.shutil, "which", lambda _name: str(script))
    assert (await client.health())["reachable"] is False


async def test_hung_altr_times_out(client):
    client._timeout = 0.5
    started = time.monotonic()
    with pytest.raises(MCPUnavailableError, match="timed out"):
        await client.call("ai_usage")
    assert time.monotonic() - started < 5


async def test_health_reports_why(client):
    assert (await client.health()) == {"configured": True, "reachable": True, "tool_count": 1}
    unset = await AltareMCPClient("").health()
    assert unset["configured"] is False and "ALTARE_TOKEN" in unset["reason"]


# ── pinned download ──────────────────────────────────────────────────────────

def _serve(monkeypatch, tmp_path, content: bytes, digest: str) -> list[str]:
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(str(request.url))
        return httpx.Response(200, content=content)

    real = httpx.AsyncClient
    monkeypatch.setattr(altare_mcp.shutil, "which", lambda _name: None)
    monkeypatch.setattr(altare_mcp, "_target", lambda: "linux-amd64")
    monkeypatch.setitem(altare_mcp.ALTR_SHA256, "linux-amd64", digest)
    monkeypatch.setattr(settings, "sqlite_db_path", str(tmp_path / "agency.db"))
    monkeypatch.setattr(
        altare_mcp.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    return hits


async def test_verified_binary_is_installed_once(monkeypatch, tmp_path):
    hits = _serve(monkeypatch, tmp_path, b"binary", hashlib.sha256(b"binary").hexdigest())
    first = await altare_mcp.ensure_cli()
    assert await altare_mcp.ensure_cli() == first
    assert len(hits) == 1
    assert os.stat(first).st_mode & 0o777 == 0o700
    with open(first, "rb") as handle:
        assert handle.read() == b"binary"


async def test_binary_with_wrong_checksum_is_never_installed(monkeypatch, tmp_path):
    _serve(monkeypatch, tmp_path, b"tampered", "0" * 64)
    with pytest.raises(MCPUnavailableError, match="checksum"):
        await altare_mcp.ensure_cli()
    assert not (tmp_path / "bin").exists()


# ── monitor ──────────────────────────────────────────────────────────────────

class _FakeClient:
    is_configured = True

    def __init__(self, *deploys: dict[str, Any]) -> None:
        self.items = list(deploys)
        self.error: Exception | None = None

    async def watched_apps(self) -> dict[str, str]:
        return {"a1": "agency"}

    async def deploys(self, app: str) -> list[dict[str, Any]]:
        if self.error:
            raise self.error
        return self.items


def _deploy(status: str, deploy_id: str = "d1", **extra: Any) -> dict[str, Any]:
    return {"id": deploy_id, "status": status, "short": "abc1234", "sha": "abc1234f",
            "message": "a change", "error": None, **extra}


async def test_failed_newest_deploy_is_critical(monkeypatch):
    monitor = AltareOpsMonitor(_FakeClient(_deploy("failed", error="npm ci exited 1"), _deploy("live", "d0")))
    [finding] = await monitor.scan()
    assert (finding.kind, finding.severity, finding.platform) == ("deploy_failed", "critical", "Altare")
    assert "npm ci exited 1" in finding.detail


async def test_old_failure_behind_a_live_deploy_is_not_reported():
    assert await AltareOpsMonitor(_FakeClient(_deploy("live"), _deploy("failed", "d0"))).scan() == []


async def test_deploy_is_stalled_only_after_the_threshold(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(altare_ops.time, "monotonic", lambda: clock[0])
    monitor = AltareOpsMonitor(_FakeClient(_deploy("deploying")))
    assert await monitor.scan() == []
    clock[0] += STALLED_DEPLOY_SECONDS + 1
    assert [f.kind for f in await monitor.scan()] == ["deploy_stalled"]


async def test_unreachable_altare_is_recorded_not_raised():
    fake = _FakeClient()
    fake.error = MCPUnavailableError("altr mcp timed out")
    monitor = AltareOpsMonitor(fake)
    assert await monitor.scan() == []
    assert "timed out" in monitor.get_status()["last_error"]


async def test_one_unreadable_app_does_not_hide_the_others():
    class _Two(_FakeClient):
        async def watched_apps(self) -> dict[str, str]:
            return {"plain-server": "db", "a1": "agency"}

        async def deploys(self, app: str) -> list[dict[str, Any]]:
            if app == "plain-server":
                raise MCPUnavailableError("not an app")
            return self.items

        async def logs(self, app: str, **_k: Any) -> list[str]:
            if app == "plain-server":
                raise MCPUnavailableError("not an app")
            return ["useful line"]

    fake = _Two(_deploy("deploying"))
    monitor = AltareOpsMonitor(fake)
    await monitor.scan()
    assert "a1" in monitor._in_progress_since
    fake.items = [_deploy("failed")]
    assert [f.kind for f in await monitor.scan()] == ["deploy_failed"]
    assert monitor._in_progress_since == {}

    original, altare_mcp._client = altare_mcp._client, fake
    try:
        evidence = await operational_incidents.gather_altare_evidence()
    finally:
        altare_mcp._client = original
    assert evidence["available"] and "useful line" in evidence["excerpt"]


async def test_finding_is_filed_once_and_named_altare(monkeypatch):
    filed: list[Any] = []

    class _Loop:
        def register_external_issue(self, issue: Any) -> bool:
            filed.append(issue)
            return True

    monkeypatch.setattr("agent.improvement_loop.get_improvement_loop", lambda: _Loop())
    monkeypatch.setattr("agent.self_healing.get_self_healing_agent", lambda: None)
    monitor = AltareOpsMonitor(_FakeClient(_deploy("failed")))
    await monitor.tick()
    await monitor.tick()
    [issue] = filed
    assert issue.issue_id.startswith("altare-")
    assert "Altare MCP" in issue.description and "Render" not in issue.description


# ── wiring ───────────────────────────────────────────────────────────────────

def test_everything_is_dormant_without_a_token(monkeypatch):
    monkeypatch.setattr(settings, "altare_token", "")
    assert settings.is_altare_ops_enabled is False
    assert "altare" not in default_mcp_servers()
    monkeypatch.setattr(settings, "altare_token", "alt_x")
    assert settings.is_altare_ops_enabled is True
    assert "altare" in default_mcp_servers()
    monkeypatch.setattr(settings, "altare_ops_enabled", "false")
    assert settings.is_altare_ops_enabled is False


async def test_registry_row_is_measured(monkeypatch, client):
    monkeypatch.setattr(settings, "altare_token", "alt_x")
    monkeypatch.setattr(altare_mcp, "_client", client)
    spec = next(s for s in mcp_registry._specs() if s.server_id == "altare")
    row = await mcp_registry._status_for(spec)
    assert (row["status"], row["tools"]) == ("connected", 1)


async def test_incident_evidence_comes_from_altare(monkeypatch, client):
    monkeypatch.setattr(altare_mcp, "_client", client)
    evidence = await operational_incidents.gather_altare_evidence()
    assert evidence["available"] and evidence["line_count"] == 2
    section = "\n".join(operational_incidents._render_section(evidence, None))
    assert "**Altare logs**" in section and "Render" not in section


@pytest.mark.parametrize("role,expected", [("user", 403), ("admin", 200)])
def test_routes_are_admin_only(monkeypatch, role, expected):
    from backend.altare_router import build_altare_router

    async def current_user() -> dict[str, str]:
        return {"role": role}

    monkeypatch.setattr(settings, "altare_token", "")
    monkeypatch.setattr(altare_ops, "_monitor", AltareOpsMonitor(_FakeClient(_deploy("failed"))))
    app = FastAPI()
    app.include_router(build_altare_router(current_user))
    http = TestClient(app)
    for path in ("health", "ops/status", "ops/scan"):
        assert http.get(f"/api/altare/{path}").status_code == expected
    if expected == 200:
        assert http.get("/api/altare/ops/scan").json()["findings"][0]["kind"] == "deploy_failed"
