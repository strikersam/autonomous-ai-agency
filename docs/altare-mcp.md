# Altare MCP: the agency watching its own deploys

The backend runs on Altare. When a build fails there, Altare keeps the previous
version running, so the agency stays up while silently not running the code on
master. `services/altare_ops.py` asks Altare every ten minutes and hands failures to
the same self-healing path the [Render monitor](render-mcp.md) uses.

## Turn it on

1. Altare console → **Team → Settings → API tokens → Create token**.
2. Choose **Custom** with only `servers:view` and `servers:console`, and limit it to
   this app. Nothing here needs more.
3. Add it to the backend app as `AGENCY_ALTARE_TOKEN`. Saving redeploys the app.

Altare reserves every variable name that starts with `ALTARE` and refuses to save it,
which is why the ones you set start with `AGENCY_`. `ALTARE_OPS_ENABLED` and
`ALTARE_OPS_INTERVAL_SECONDS` are changed in Settings → Platform controls instead. `AGENCY_ALTARE_TOKEN` is not
`AGENCY_ALTARE_API_KEY`: the latter is a key for Altare's model API.

## What it does

| Signal | When |
|---|---|
| `deploy_failed` (critical) | the newest deploy failed |
| `deploy_stalled` (high) | the newest deploy has been building for 30 minutes |

Each finding opens an improvement issue and a verified heal, at most once every six
hours per deploy. The loop is read-only: it never deploys, restarts or edits variables.

Not covered: a push Altare never deployed (`deploy-backend.yml` checks that after every
merge and twice a day), memory (Altare's MCP server has no metrics tool for apps), restarts, and
errors the running app logs (`agent/log_monitor.py` already heals those).

Also available once the token is set:

- **Providers → MCP** shows a measured `altare` row.
- `run_code` programs can call `mcp.altare.app_deploys(app=...)` and the other allowed tools.
- Incident reports quote Altare's logs instead of Render's.
- `GET /api/altare/health`, `/api/altare/ops/status`, `/api/altare/ops/scan` (admin only).

## Security

- `READ_TOOLS` in `packages/integrations/altare_mcp.py` is an allow-list. Do not replace
  it with "anything annotated read-only": `server_read_file` is, and it can read the
  server's environment file with every secret in it.
- `altr` is downloaded on first use at a pinned version and refused if its SHA-256 differs.
  To upgrade, change `ALTR_VERSION` and `ALTR_SHA256` together.
  An `altr` already on PATH is used as it is, unchecked.
- The `altr` process receives this token (as `ALTARE_TOKEN`) and no other variable of the backend.

## Coding sessions

`.mcp.json` declares `altare` as `altr mcp`. It needs the CLI
(`curl -fsSL https://altare.gg/install.sh | sh`) and either `altr login` or
`ALTARE_TOKEN` in that session's environment. Without them the entry just fails to connect.
Unlike the agency, such a session gets every `altr` tool, limited only by its sign-in, so
prefer a view-only `ALTARE_TOKEN` over `altr login`.
