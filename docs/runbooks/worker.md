# Worker Service — Operations Runbook

## Overview

The **always-on worker** (`worker_main.py`) runs the `RuntimeManager`,
`TaskDispatcher`, CEO `Agency` loop, and `SCHEDULER` **without** the FastAPI
HTTP server.  On Render's free tier the web service sleeps when idle (≥15 min
of no inbound traffic), stopping task execution.  The worker keeps running 24×7
regardless of web traffic.

---

## Architecture

```
┌──────────────────────────────────┐   ┌──────────────────────────────────┐
│  Web service (local-llm-server)  │   │  Worker (local-llm-server-worker)│
│  - FastAPI HTTP endpoints         │   │  - RuntimeManager                │
│  - Admin dashboard               │   │  - TaskDispatcher (poll every 10s)│
│  - RUN_BACKGROUND_IN_WEB=false   │   │  - AgentScheduler                │
└──────────────────────────────────┘   │  - CEO Agency loop               │
              ↓ same DB ↑              └──────────────────────────────────┘
        ┌─────────────┐
        │  MongoDB    │   (or SQLite for local dev)
        └─────────────┘
```

Both processes share the same database.  Tasks created via the API are
immediately visible to the worker's dispatcher.

---

## Deployment on Render

### First-time setup

1. Add the worker service from `render.yaml` (it's declared under `services`).
2. Set `MONGO_URL` on **both** the web and worker service to the same Atlas URL.
3. Once the worker is healthy, flip the web service env var:
   ```
   RUN_BACKGROUND_IN_WEB=false
   ```
   This stops the web process from also running background services.

### Verifying the worker is alive

```bash
# Check recent dispatcher logs
render logs --service local-llm-server-worker --tail 50

# Or POST a task to the web service that shares this worker's MONGO_URL
# and confirm it reaches COMPLETED status. Set WEB_URL to that service's URL
# (the production backend is on Altare):
WEB_URL=https://autonomous-ai-agency.go.altare.global
curl -X POST "$WEB_URL/api/tasks" \
  -H "Authorization: Bearer $API_KEY" \
  -d '{"title":"ping","description":"echo hello"}'
```

---

## Local development

The web process runs background services by default (`RUN_BACKGROUND_IN_WEB=true`).
You only need `worker_main.py` when testing the worker separately:

```bash
# Terminal 1 — web (no background services)
RUN_BACKGROUND_IN_WEB=false uvicorn backend.server:app --port 8001

# Terminal 2 — worker
STORAGE_BACKEND=sqlite python worker_main.py
```

---

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `RUN_BACKGROUND_IN_WEB` | `true` | Set `false` on the web service when the worker is running |
| `STORAGE_BACKEND` | `mongodb` | `sqlite` for local dev / `mongodb` for production |
| `MONGO_URL` | — | Required when `STORAGE_BACKEND=mongodb` |
| `REDIS_URL` | — | Optional; enables cross-process task claim locking (see Task 4) |

---

## What the web process does when the worker runs the tasks

With `RUN_BACKGROUND_IN_WEB=false` the web process starts no task, CEO cycle or schedule. Buttons
on the board and "Run now" put the task in the queue; the worker takes it at its next look (a few
seconds). Schedules are read from the database every 15 seconds on both sides. The Doctor row
"Task worker" comes from a note the worker writes every 30 seconds and fails after 3 silent minutes.
**With the worker down, no task runs.** To go back, stop the worker first, then set
`RUN_BACKGROUND_IN_WEB=true`: the run lease keeps a task from running twice, but schedules would fire in
both (steps in `docs/deploy/hoody.md`).

## Graceful shutdown

On `SIGTERM` or `SIGINT` the worker starts no new task, waits up to `WORKER_FINISH_MINUTES` (0) for
the running ones, and then stops. A task that takes longer goes on later from its last finished step.
The host must wait longer than that before it kills the process (`stop_grace_period` in
`deploy/hoody/worker.yml`; Render allows 30 seconds).

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Tasks stuck in PENDING | Worker not running | Check Render worker service logs |
| Tasks executed twice | Both web + worker running background services | Set `RUN_BACKGROUND_IN_WEB=false` on web |
| Worker crashes on startup | Missing `MONGO_URL` | Add env var or set `STORAGE_BACKEND=sqlite` |
| "DB bootstrap deferred" in logs | Transient Atlas connection issue | Harmless — worker retries next dispatcher cycle |
