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

The script submits the QA regression investigation, starts worker w1, waits until it is inside
the root cause step (in local mode, inside the model call), kills it with `Popen.kill()`,
starts w2, which waits out w1's lease and takes over, approves, and checks that steps finished
before the kill ran once and the report was published exactly once. Output and `summary.json`
go to `.data/demo-durable-qa/<timestamp>/`; the report to `.data/qa-outbox/<run_id>.json`.

Results on 2026-12-14 (this branch): both modes `PASS`; local mode used `qwen3.6:35b-a3b`
through Ollama, two root cause tool calls of about 150 s each; `root_cause` ran twice (once in
the killed worker, once after takeover), every other step once; one committed publish.

## Troubleshooting

| Symptom | Check |
|---|---|
| Run stays `running` after a crash | `RUNS_RECOVERY_ENABLED`; lease TTL not yet passed; a worker alive in the Workers panel |
| Nothing is claimed | fleet paused/draining, kill switch, worker not started (`RUNS_COMPOSITION_WORKER_ENABLED`) |
| Run `retrying` with `waiting_for_provider` | `PROVIDER_PRIVACY_MODE` allows no reachable provider; see local status |
| Parked with `uncertain_side_effect` | read the run's operations and events and check the remote effect by hand. There is no resume for this park yet (tracked in `docs/plans/2026-12-14-local-first-durable-agency-followups.md`, B9); cancel the run (`POST /api/runs/{id}/cancel`) and start a new one once you know whether the effect happened. A new run has its own operation ledger and does not see the old run's: if the effect did happen, the new run does it again (the QA workflow, for example, publishes another report under the new run id). Restart only once a repeat is harmless or you have undone or reconciled the first effect by hand |
| `dead_letter` | read events; fix the cause. A task-bound run: `POST /api/runs/{id}/retry`. A composition root has no task, so retry does not apply: start a new composition |
