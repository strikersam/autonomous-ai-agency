# MCP secret-safety audit (2026-12)

Issue #2018, item 3. Question: how do MCP server credentials reach the MCP
client, and does any credential travel through subprocess argv or show up in
logs, exception messages or dashboard rows?

Line numbers are for branch `fix/mcp-secret-audit` (fixed code), cut from
master `35db5011`. Tests are in `tests/test_mcp_secret_safety.py`.

## Scope: what was checked

| Surface | File | What carries a credential |
|---|---|---|
| Generic MCP client | `agent/mcp_client.py` | `MCP_SECRET_TOKEN` or a caller-supplied `secret_token`, plus the endpoint URL |
| Server catalogue (config loader) | `packages/integrations/mcp_registry.py` | `RENDER_MCP_URL`, `PLAYWRIGHT_MCP_URL` shown in the dashboard; probes build `MCPClient`s |
| Render MCP facade | `packages/integrations/render_mcp.py` | `RENDER_API_KEY` passed as the bearer token; `health()` returns the URL and the failure reason |
| Settings source | `packages/config/settings.py:251`, `:257` | `render_api_key`, `render_mcp_url` read from env |
| Code-mode MCP bridge | `agent/code_mode_connectors.py:240-252` | wraps the Render client; no credential of its own |
| Coding-session config | `.mcp.json:7`, `harness/connectors/mcp.example.json:5` | `${RENDER_API_KEY}` placeholder |
| In-process MCP server (read for context, not changed) | `mcp_server/workspace.py`, `mcp_server/server.py` | `GITHUB_TOKEN`/`GH_TOKEN`, `MCP_SECRET_TOKEN` |

How the checks were done: by reading the code at each location above, by
grepping for `subprocess`, `create_subprocess`, `Popen` and every `log.` call
in the client-side files, and by running the client against an
`httpx.MockTransport` with an endpoint URL that holds a credential in its
userinfo and in its query string.

## Findings

### F1 (fixed): endpoint-URL credentials leaked into exception messages

Before the fix, `MCPClient._rpc` built its error from `f"...: {exc}"` for any
`httpx.HTTPStatusError`. httpx puts the full request URL into that message
(`Client error '401 Unauthorized' for url 'https://user:KEY@host/mcp?api_key=KEY'`).
The message then reached:

* `RenderMCPClient.health()["reason"]`, and through it the `/api/render/health`
  response and the ops loop,
* `mcp_registry._status_for()["reason"]`, the Providers → MCP dashboard row,
* any caller that logs `MCPUnavailableError`. The exception also chained the
  httpx cause (`from exc`), so `log.exception` printed the raw URL a second
  time in the traceback.

This only matters when an operator puts a credential in `RENDER_MCP_URL` or
`PLAYWRIGHT_MCP_URL`. Hosted MCP gateways that take `?api_key=` do exactly that.

**Fix:** `agent/mcp_client.py:128` `redact_url()` masks the userinfo and any
query value whose key looks like a credential (`key`, `api_key`, `token`,
`secret`, `password`, `sig`, …). `:160` `scrub_text()` applies that masking to
every URL inside a piece of free text and replaces the client's exact bearer
token. `_rpc` (`:497-516`) scrubs all three messages it raises and now raises
`from None`, so the cause no longer carries the raw URL.

### F2 (fixed): `notify()` logged the raw exception

Before the fix, `agent/mcp_client.py` `notify()` logged `exc` verbatim at
WARNING, and a transport error naming the URL went straight to the log.
**Fix:** `:549` logs `self._scrub(str(exc))`.

### F3 (fixed): a server that echoed the bearer token turned it into an exception message

If a misbehaving or hostile MCP server echoes `Authorization: Bearer <token>`
in a JSON-RPC error or an `isError` text, that text became the `RuntimeError`
message and anything that logged it would record the token.
**Fix:** `_rpc` (`:513`), `call_tool` (`:614`) and `call_tool_structured`
(`:649`) scrub the client's own token out of server-supplied error text.

### F4 (fixed): the dashboard and health payloads showed the raw endpoint URL

Before the fix, the `cmd` column for the `render` and `playwright` rows came
straight from `settings.render_mcp_url` and `settings.playwright_mcp_url`, and
`RenderMCPClient.health()["url"]` returned `self.url` unredacted.
**Fix:** `mcp_registry.py:194` and `:296` wrap these values in `redact_url()`,
and `:360`, `:377`, `:397` and `:401` scrub probe reasons and the WARNING log.
In `render_mcp.py`, `:309` scrubs the failure reason, including the API key,
and `:315` redacts the URL.

### F5 (not fixed, out of scope): httpx's own INFO log prints the full URL

httpx logs `HTTP Request: POST <full url> "HTTP/1.1 200 OK"` at INFO on the
`httpx` logger for every client in the process, MCP or not. Only
`telegram_bot.py:89` raises that logger to WARNING. With a credential in an MCP
URL, the credential reaches the backend log through this line. The fix belongs
in process-wide logging configuration: a redacting filter on, or a WARNING
level for, the `httpx` logger. The MCP client is the wrong place for it.
No test pins this: whether the line is emitted depends on the global
log level, and other tests change that level, so a pinned test was
order-dependent.

### F6 (no defect): MCP credentials never reach subprocess argv on the client side

`agent/mcp_client.py`, `mcp_registry.py` and `render_mcp.py` spawn no
processes. A grep for `subprocess|create_subprocess|Popen` finds nothing, and
`test_no_mcp_client_path_spawns_a_subprocess` patches all three spawn
functions and drives `initialize`, `notify`, `list_tools` and `call_tool`. The
bearer token travels only in the `Authorization` header (`:351`), never in the
URL or the body (`test_token_travels_in_authorization_header_not_url`).
`.mcp.json:7` uses a `${RENDER_API_KEY}` placeholder, not a literal.
`harness/connectors/mcp.example.json:5` passes `-e RENDER_API_KEY` to
`docker run`: that is the variable name, and docker reads the value from the
environment, so the value stays out of argv. The stdio rows in the catalogue
(`github`, `codebase-memory`) are display strings. The backend never runs
them.

### F7 (not fixed, out of scope, high severity): the in-process MCP server puts `GITHUB_TOKEN` in git argv

This is outside the client and config loader, so it is reported here and not
changed:

* `mcp_server/workspace.py:94-101` `clone()` rewrites the URL to
  `https://<token>@github.com/...` and runs `git clone ... <authed_url> .`. The
  token sits in argv, which other users on the host can read through
  `/proc/<pid>/cmdline` and `ps`, for the whole clone. It is also written to
  `.git/config` until the follow-up `remote set-url`.
* `mcp_server/workspace.py:152-160` `push()` runs
  `git remote set-url origin https://<token>@github.com/...`. The token is in
  argv again and stays in `.git/config` for the duration of the push.
* `mcp_server/workspace.py:236-251` `run_command()` starts an agent-chosen
  shell command without an `env=` argument, so the command inherits the whole
  server environment, including `MCP_SECRET_TOKEN`, `GITHUB_TOKEN` and the
  provider keys. An agent that runs `env` can read every one of them.

Suggested fix, in a separate change: pass the token through git's environment
(`GIT_CONFIG_COUNT=1`,
`GIT_CONFIG_KEY_0=http.https://github.com/.extraheader`,
`GIT_CONFIG_VALUE_0=Authorization: Basic <b64(x-access-token:TOKEN)>`) via
`_run(env=...)`. Neither argv nor `.git/config` then ever holds it. Give
`run_command` an allow-listed environment.

### F8 (note): pre-existing direct env reads in `agent/mcp_client.py`

`agent/mcp_client.py` reads `os.environ` directly at `:107`
(`MCP_TOOLS_LIST_DEFAULT_TTL_MS`), `:291` (`MCP_SECRET_TOKEN`) and in
`get_mcp_client` (`MCP_SERVER_BASE_URL`, `PORT`), which departs from CLAUDE.md
rule 5. These reads do not leak a secret, and they are left unchanged to keep
this change small.

## Optional fail-closed mode: not built

A "failing MCP-backed gate blocks the step" mode cannot live inside the
client. Whether to continue after an MCP failure is decided in `agent/loop.py`.
Every routed call (`search_code` near `:1568`, `apply_diff` near `:1755`, the
fs/edit routing near `:2109`, `write_file`/`run_command` near `:2220`) catches
`MCPUnavailableError` and falls back to host `WorkspaceTools`.

The client could block a step in only two ways, and both are ruled out:

* Editing those handlers. `agent/loop.py` is a hot module under CLAUDE.md
  rule 40.
* Raising a different exception type that slips past those `except` clauses.
  That would also change behaviour for `render_mcp`, `services/e2b_sandbox.py`
  and `services/render_ops.py`, which rely on `MCPUnavailableError` to degrade.

The mode was therefore not built, and no control was added.

## Tests

`tests/test_mcp_secret_safety.py` has 11 tests. With only the helpers in place
and before the wiring, 8 of them failed, covering F1–F4. All 11 pass with the
fix.
