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

Not covered: a push Altare never deployed (see below), memory and a stopped app (both: [uptime watchdog](runbooks/uptime-watchdog.md)), and
errors the running app logs (`agent/log_monitor.py` already heals those).

Also available once the token is set:

- **Providers → MCP** shows a measured `altare` row.
- `run_code` programs can call `mcp.altare.app_deploys(app=...)` and the other allowed tools.
- Incident reports quote Altare's logs instead of Render's.
- `GET /api/altare/health`, `/api/altare/ops/status`, `/api/altare/ops/scan` (admin only).

## Dropped pushes

Altare sometimes never deploys a push, and says nothing. Two things look for that:

- `deploy-backend.yml` on GitHub checks after every merge and twice a day, calls the deploy
  hook once after six minutes, and fails visibly when the commit stays away. Altare's bot
  protection refuses many GitHub runners (HTTP 403), so this call often does not arrive.
- `services/deploy_catchup.py` runs in the backend itself, where the call gets through. It
  compares its own commit with master every two minutes and calls the hook when a merge is
  not live after ten, up to three times if the call is refused.

To turn the second one on, copy the deploy hook's URL (Deployments → Deploy hooks) into the
app's environment as `AGENCY_DEPLOY_HOOK_SECRET_URL`. It needs no `AGENCY_ALTARE_TOKEN`. Anyone
who has that URL can start a deploy, so treat it like a password. The switch is **Repeat dropped
deploys** in Settings → Platform controls.

It acts only on merges that arrived while the build was running. A build that started
behind master may be a rollback and is left alone; the GitHub check still reports it, and
its hook call, when it gets through, deploys master. So a merge dropped while an earlier one
was still building, or just before the backend restarted, is not asked for from here: use
**Deploy latest** in the console. Nothing is asked for while the saved switch cannot be read.

## Deploys that wait for running tasks

A deploy replaces the app and cuts off the tasks running in it. They go on afterwards from
their last finished step, but that costs time and attempts. `services/quiet_deploy.py` avoids it:
after a merge no new task starts, the running ones finish, and only then is the deploy hook called.
Merges that arrive meanwhile go out together. New tasks stay in the queue until the new version is up.

1. Set `AGENCY_DEPLOY_HOOK_SECRET_URL` (see above).
2. Settings → Platform controls: turn on **Deploy only when no task is running**.
3. Altare console → the app → Deployments → Settings: set **When you push** to **Do nothing**.
   Until then Altare still deploys each push at once.

A merge that is already waiting to go live when you turn the switch on is not deployed; use
**Deploy latest** or wait for the next merge. To go back, do step 3 first (**Deploy automatically**),
then turn the switch off. With "Do nothing" in Altare and the switch off, only **Repeat dropped
deploys** is left, which skips merges after a rollback or a restart.

- A task that runs longer than `DEPLOY_MAX_WAIT_MINUTES` (60) is cut off all the same and goes on later.
- After a rollback in the console, the commit that was rolled back is not deployed again. The next merge is.
- **Run** and **Retry** answer as usual while a deploy waits; the task stays in the queue until the new version is up.
- A version that crashes before its first check (about two minutes) and was not asked for by name, such as one started
  with **Deploy latest**, can be deployed once more after a rollback. Roll back again and it stays away.
- Only task runs are waited for. A review, a CEO cycle or a chat answer in progress is cut off as before.
- Saving a variable or restarting in the console, and a crash, do not wait either.
- `GET /api/health` says `deploys_when_quiet`, so the GitHub check waits up to 75 minutes and never asks itself.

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
