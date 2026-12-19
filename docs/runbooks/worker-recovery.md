# Runbook: composition workers and crash recovery

## Turn it on

Settings → Platform controls:
- "Run multi-step compositions in this process" (`RUNS_COMPOSITION_WORKER_ENABLED`), restart;
- "Resume runs after a crash" (`RUNS_RECOVERY_ENABLED`): without it a dead worker's run is
  left as it is (visible in Runs). The retry button accepts only a task-bound run that is
  already `failed`, `timed_out`, `dead_letter` or `cancelled`; anything else, a crashed run
  still shown `running` included, answers 409, and a composition always does. Cancelling
  a `running` run only sets `cancel_requested`: if its worker crashed, the run stays
  `running` and retry still answers 409. For a crashed run, turn recovery on:
  `packages/runs/recovery.py` claims a task run once its lease has expired and the record
  has not changed for a whole lease TTL, and reconciles its side effects. Then it queues the
  run again with backoff, dead letters it past `RUNS_MAX_ATTEMPTS`, or, when an operation's
  outcome is unknown, parks it in `waiting_for_approval` (reason `uncertain_side_effect`;
  see Troubleshooting below) for a person. An enabled composition worker does the same for a
  composition. A terminal composition needs a new submission, which can repeat side effects
  the old one completed.

Use SQLite (one host) or MongoDB (several hosts). The memory backend recovers nothing.

## See and control workers

Runs screen → Workers panel (admin), or:

```bash
curl "$BASE/api/runs/workers" -H "Authorization: Bearer $TOKEN"
curl -X POST "$BASE/api/runs/workers/command" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d '{"command": "drain"}'          # all workers
curl -X POST "$BASE/api/runs/workers/command" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d '{"command": "pause", "worker_id": "host-123-abcd"}'
```

`pause`: no new claims (a run in progress finishes its pass). `drain`: same, then the worker
loop exits. `resume`: clears both. The kill switch (`AGENCY_KILL_SWITCH`) also stops claims;
workers re-read dashboard overrides every 15 seconds. An unreadable control document pauses
the worker (fails closed).

## Approvals

A parked composition shows "Waiting for your approval" on its run page. The approval is bound
to the outputs of the finished steps; if a recovered step changed them, the old approval is
reported `approval_stale` and a new one is requested. Admins decide; approvals expire.

## Demonstration (real processes)

```bash
python scripts/demo_durable_qa.py run --mode local --auto-approve          # Ollama model
python scripts/demo_durable_qa.py run --mode deterministic --auto-approve  # no model, labelled
```

The script submits the QA regression investigation, starts worker w1, waits until the root cause
step's child run is running (in local mode, until it has started a model request), kills it
with `Popen.kill()` and prints whether a model request was in flight at that moment (the kill
can land between requests: it is measured, not assumed),
starts w2, which waits out w1's lease and takes over, approves, and checks that steps finished
before the kill ran once and the report was published exactly once. Output and `summary.json`
go to `.data/demo-durable-qa/<timestamp>/`; the report to `.data/qa-outbox/<run_id>.json`.

Results on 2026-12-14 (this branch): both modes `PASS`; local mode used `qwen3.6:35b-a3b`
through Ollama, two root cause tool calls of about 150 s each; `root_cause` ran twice (once in
the killed worker, once after takeover), every other step once; one committed publish.

## Verified on a real MongoDB

Every two-worker test in `tests/test_runs_worker.py` also runs against a real MongoDB
(`open_pair("mongo_live")` in `tests/_runs_backends.py`: two separate Motor clients, standing
in for two processes, on a fresh database that is dropped afterwards). It uses
`settings.mongo_url`, only when every host in it is local, and skips when no MongoDB answers.
CI runs it against the `mongo:7` service in `ci.yml`.

Result (2026-12-19, CI run 50444391066, `Test (Python 3.13)`): all 17 `[mongo_live]` cases
passed. These cover lease takeover after a worker dies, reuse of finished steps, the
uncertain-operation defer and park, and resolving that park. Locally, without MongoDB, the same cases skip:

```bash
docker run -d -p 27017:27017 mongo:7
pytest tests/test_runs_worker.py          # sqlite and mongo_live cases
```

Turning `RUNS_RECOVERY_ENABLED` on by default is a separate decision, for its own PR.

## Troubleshooting

| Symptom | Check |
|---|---|
| Run stays `running` after a crash | `RUNS_RECOVERY_ENABLED`; lease TTL not yet passed; a worker alive in the Workers panel |
| Nothing is claimed | fleet paused/draining, kill switch, worker not started (`RUNS_COMPOSITION_WORKER_ENABLED`) |
| Run `retrying` with `waiting_for_provider` | `PROVIDER_PRIVACY_MODE` allows no reachable provider; see local status |
| Parked with `uncertain_side_effect` | a composition worker parks a root only after the operation's deadline has passed (before it, recovery waits in `recovering` with `not_before` set and reconciles again; event `recovery_deferred`) and no reconciler could tell the outcome. Read the run's operations and events and check the remote effect by hand, then answer with `POST /api/runs/{id}/operations/{op_id}/resolve` (admin, body `{happened, note}`). `happened: true` commits the operation: the step resumes and its replay check skips the effect. `happened: false` fails it so the step may run it again, and is accepted only when a reconciler that reads the remote side answered "not done" (`remote_not_done_at` on the operation); otherwise it answers 409, because a passed deadline or a newer lease does not prove the old call stopped. The root resumes once no operation is left `executing`. Or cancel the run (`POST /api/runs/{id}/cancel`); a new run has its own ledger and repeats an effect that did happen |
| `dead_letter` | read events; fix the cause. A task-bound run: `POST /api/runs/{id}/retry`. A composition root has no task, so retry does not apply: start a new composition |
