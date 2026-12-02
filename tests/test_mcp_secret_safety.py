"""Secret safety for the MCP client and the MCP server catalogue (issue #2018 item 3).

The audit (docs/research/mcp-secret-audit-2026-12.md) checked every path an MCP
credential can travel. These tests pin the results:

  * the bearer token rides in the ``Authorization`` header, never in a URL,
  * no MCP client path spawns a subprocess, so no credential reaches argv,
  * a credential embedded in an MCP endpoint URL (userinfo or a query
    parameter) never reaches an exception message, a log record, or the
    dashboard row — httpx puts the full request URL into ``HTTPStatusError``,
    which the client used to copy verbatim into ``MCPUnavailableError``.
"""
from __future__ import annotations

import asyncio
import logging
import subprocess
from typing import Any

import httpx
import pytest

from agent import mcp_client
from agent.mcp_client import MCPClient, MCPUnavailableError, redact_url

TOKEN = "mcp-bearer-SECRET-0123456789abcdef"
QUERY_SECRET = "qs-SECRET-fedcba9876543210"
USERINFO_SECRET = "ui-SECRET-a1b2c3d4e5f6"
URL_WITH_SECRETS = f"https://ops:{USERINFO_SECRET}@mcp.example.test/mcp?api_key={QUERY_SECRET}&region=eu"
SECRETS = (TOKEN, QUERY_SECRET, USERINFO_SECRET)
_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _patch_transport(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    """Route every ``httpx.AsyncClient`` the MCP client builds through ``handler``."""
    seen: list[httpx.Request] = []

    def _record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(_record)
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(mcp_client.httpx, "AsyncClient", _factory)
    return seen


def _assert_clean(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"secret leaked: {secret!r} in {text!r}"


def _repo_log_text(caplog: pytest.LogCaptureFixture) -> str:
    """Log text emitted by this repo's loggers (everything except httpx's own).

    httpx's INFO "HTTP Request: POST <url>" line is process-wide library
    behaviour whose visibility depends on global logging config (audit F5).
    """
    return "\n".join(
        record.getMessage() for record in caplog.records
        if not record.name.startswith(("httpx", "httpcore"))
    )


def _ok_tools(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"tools": []}})


# ── where the credential travels ─────────────────────────────────────────────


async def test_token_travels_in_authorization_header_not_url(monkeypatch):
    seen = _patch_transport(monkeypatch, _ok_tools)
    client = MCPClient("https://mcp.example.test", secret_token=TOKEN, rpc_path="/mcp")
    await client.list_tools()
    assert seen, "the client made no request"
    request = seen[0]
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in str(request.url)
    assert TOKEN.encode() not in request.content


async def test_no_mcp_client_path_spawns_a_subprocess(monkeypatch):
    """No argv can carry an MCP credential because the client never forks."""
    spawned: list[Any] = []

    def _no_popen(*args: Any, **kwargs: Any) -> None:
        spawned.append(args)
        raise AssertionError("MCP client spawned a subprocess")

    async def _no_exec(*args: Any, **kwargs: Any) -> None:
        spawned.append(args)
        raise AssertionError("MCP client spawned a subprocess")

    monkeypatch.setattr(subprocess, "Popen", _no_popen)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _no_exec)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", _no_exec)

    def _handler(request: httpx.Request) -> httpx.Response:
        body = request.read().decode()
        if '"tools/call"' in body:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {
                "content": [{"type": "text", "text": "ok"}]}})
        if '"initialize"' in body:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})
        return _ok_tools(request)

    _patch_transport(monkeypatch, _handler)
    client = MCPClient(URL_WITH_SECRETS, secret_token=TOKEN, rpc_path="")
    await client.initialize()
    await client.notify("notifications/initialized")
    await client.list_tools()
    assert await client.call_tool("echo", {}) == "ok"
    assert spawned == []
    for argv in spawned:
        _assert_clean(" ".join(map(str, argv)))


# ── credentials in the endpoint URL ──────────────────────────────────────────


def test_redact_url_strips_userinfo_and_secret_query_params():
    redacted = redact_url(URL_WITH_SECRETS)
    _assert_clean(redacted)
    assert "mcp.example.test/mcp" in redacted
    assert "region=eu" in redacted          # non-secret parameters stay readable
    assert redact_url("http://127.0.0.1:10000/mcp") == "http://127.0.0.1:10000/mcp"
    for name in ("token", "access_token", "accessToken", "apiKey", "X-Api-Key", "sig"):
        assert redact_url(f"https://h/mcp?{name}=S3CR3T") == f"https://h/mcp?{name}=***"
    assert redact_url("") == ""


@pytest.mark.parametrize("status", [401, 403, 500])
async def test_http_error_message_and_logs_omit_url_secrets(monkeypatch, caplog, status):
    _patch_transport(monkeypatch, lambda request: httpx.Response(status, text="nope"))
    client = MCPClient(URL_WITH_SECRETS, secret_token=TOKEN, rpc_path="")
    caplog.set_level(logging.DEBUG)
    for _ in range(3):  # third failure opens the breaker and logs a warning
        with pytest.raises(MCPUnavailableError) as info:
            await client.list_tools()
        _assert_clean(str(info.value))
        assert "mcp.example.test" in str(info.value)   # still diagnosable
    assert "circuit breaker OPEN" in caplog.text
    _assert_clean(_repo_log_text(caplog))



async def test_notify_failure_log_omits_url_secrets(monkeypatch, caplog):
    def _boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    _patch_transport(monkeypatch, _boom)
    client = MCPClient(URL_WITH_SECRETS, secret_token=TOKEN, rpc_path="")
    caplog.set_level(logging.DEBUG)
    await client.notify("notifications/initialized")
    assert "notifications/initialized" in caplog.text
    _assert_clean(_repo_log_text(caplog))


async def test_server_echoing_the_bearer_token_is_scrubbed(monkeypatch, caplog):
    """A misbehaving server that echoes our Authorization header must not
    turn the bearer token into an exception message a caller logs."""
    def _echo(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {
            "code": -32000, "message": f"bad auth: {request.headers['Authorization']}"}})

    _patch_transport(monkeypatch, _echo)
    client = MCPClient("https://mcp.example.test", secret_token=TOKEN)
    with pytest.raises(RuntimeError) as info:
        await client.list_tools()
    _assert_clean(str(info.value))
    assert "bad auth" in str(info.value)


# ── the catalogue (MCP server config loader) and the Render facade ────────────


def test_registry_rows_do_not_display_url_secrets(monkeypatch):
    from packages.config import settings
    from packages.integrations import mcp_registry

    monkeypatch.setattr(settings, "render_api_key", TOKEN)
    monkeypatch.setattr(settings, "render_mcp_url", URL_WITH_SECRETS)
    monkeypatch.setattr(settings, "playwright_mcp_url", URL_WITH_SECRETS)
    rows = mcp_registry.list_specs()
    by_id = {row["id"]: row for row in rows}
    assert "mcp.example.test" in by_id["render"]["cmd"]
    for row in rows:
        _assert_clean(repr(row))


async def test_render_health_omits_url_secrets(monkeypatch):
    from packages.integrations.render_mcp import RenderMCPClient

    _patch_transport(monkeypatch, lambda request: httpx.Response(401, text="nope"))
    unreachable = await RenderMCPClient(url=URL_WITH_SECRETS, api_key=TOKEN).health()
    assert unreachable["reachable"] is False
    _assert_clean(repr(unreachable))

    def _ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"tools": []}})

    _patch_transport(monkeypatch, _ok)
    reachable = await RenderMCPClient(url=URL_WITH_SECRETS, api_key=TOKEN).health()
    assert reachable["reachable"] is True
    assert "mcp.example.test" in reachable["url"]
    _assert_clean(repr(reachable))


async def test_registry_status_reason_omits_url_secrets(monkeypatch):
    from packages.config import settings
    from packages.integrations import mcp_registry

    monkeypatch.setattr(settings, "playwright_mcp_url", URL_WITH_SECRETS)
    _patch_transport(monkeypatch, lambda request: httpx.Response(401, text="nope"))
    spec = mcp_registry._playwright_spec()
    row = await mcp_registry._status_for(spec)
    assert row["status"] == "error"
    _assert_clean(repr(row))


@pytest.mark.parametrize(
    "url",
    [
        "https://h/mcp#access_token=SECRETVAL",
        "https://h/mcp?a=1;token=SECRETVAL",
        "https://h/mcp?code=SECRETVAL",
        "https://h/mcp?bearer=SECRETVAL",
        "https://h/mcp?apikey%5B%5D=SECRETVAL",
        "https://h/mcp;jsessionid=SECRETVAL",
    ],
)
def test_redact_url_masks_fragments_semicolons_and_more_key_names(url):
    from agent.mcp_client import redact_url

    assert "SECRETVAL" not in redact_url(url)


def test_redact_url_keeps_non_secret_parameters_byte_for_byte():
    from agent.mcp_client import redact_url

    assert redact_url("https://h/mcp?a=1;b=x%20y&token=s") == "https://h/mcp?a=1;b=x%20y&token=***"


def test_scrub_text_masks_a_percent_encoded_copy_of_the_token():
    from agent.mcp_client import scrub_text

    token = "tok/abc+123=="
    out = scrub_text("echo tok%2Fabc%2B123%3D%3D and tok/abc+123==", token)
    assert "abc" not in out


def test_scrub_text_leaves_text_alone_for_a_very_short_token():
    from agent.mcp_client import scrub_text

    assert scrub_text("the cat sat", "at") == "the cat sat"
