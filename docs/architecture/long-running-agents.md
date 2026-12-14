# Long-running agents

How work that takes hours or days runs, waits and survives failures. Decisions:
`docs/adr/durable-execution-engine.md`, `docs/adr/local-first-provider-routing.md`.

## Two entry points, one run layer

```
POST /api/runs ─► task ─► tasks/dispatcher.py ─► runtime adapter      (one agent)
register_workflow + submit ─► composition root ─► CompositionWorker   (many steps)
                                   │
                                   ▼
          packages/runs: RunRecord · lease · ledger · approvals · artifacts · checkpoints
```

Both write the same run records, so the dashboard's Runs screen, cancel and the event
timeline work for either. Retry (`POST /api/runs/{id}/retry`) is for task-bound runs only:
a composition root has no task, so the endpoint answers 409. An unfinished composition is
picked up again by an enabled composition worker (with `RUNS_RECOVERY_ENABLED` on); a
terminal one is not retried, you submit a new composition, and a new run can repeat
side effects the old one already completed.

## A composition, step by step

1. `CompositionWorker.submit(workflow, payload, idempotency_key=...)` creates a `queued`
   root with `dispatch = {kind: composition, workflow, input}` (input redacted; never a
   secret; the factory rebuilds the steps from it).
2. A worker's tick scans roots in `queued`, `retrying`, `waiting_for_approval` and in-flight
   states, asks `runnable()` why each may run (`queued`, `retry_due`, `approval_decided`,
   `abandoned`, `cancel`, `deadline`), claims it with the run lease, and writes the fencing
   token, owner and heartbeat onto the record.
3. `Composer(fence_token=...)` runs the steps. Each step is a child run; finished children
   are reused on resume, never re-run. A step that needs a model calls `ProviderRouter`
   (privacy mode applies). A step with an external effect takes `current_lease()` and goes
   through `OperationLedger` (intent, executing, committed) with a reconciler.
4. Bounded waits hold no worker:
   - approval step → root `waiting_for_approval`; the worker opens a `RunApprovals` record
     bound to a digest of the finished steps' outputs; it resumes only when that approval
     (not a stale one) is granted, or on denial;
   - no allowed model provider → the step raises `RetryLater` → root `retrying` with
     `waiting_reason=waiting_for_provider` and backoff `RUNS_RETRY_BACKOFF_BASE_SEC x 2^(n-1)`,
     capped at 15 minutes.
5. While working, the worker renews the lease and writes a bounded checkpoint (goal,
   finished and pending steps by reference, pending approval, artifacts, models, recovery
   history; no transcript) to the checkpoint mirror, sealed with a sha256.

## When things fail

| Failure | What happens |
|---|---|
| Worker process killed | its lease expires (`RUNS_LEASE_TTL_SEC`); another worker (with `RUNS_RECOVERY_ENABLED`) walks the root to `recovering`, reconciles started operations, then resumes; finished steps are reused |
| Side effect outcome unknown | root parked in `waiting_for_approval` with `uncertain_side_effect`; a person decides |
| Repeated crashes | after `RUNS_MAX_ATTEMPTS`: `failed` then `dead_letter` |
| Stale worker wakes up | its writes carry an old fencing token and are refused (`FencedOut`) |
| Model provider down / not allowed | `retrying`, bounded backoff; no paid escalation |
| Checkpoint corrupt | the previous good one is used; `health()` reports the fallback |
| Kill switch on | no new claims; the composer's guardian stops running compositions |
| Deadline passed / cancel requested | settled by the worker, children first |

## Limits that bound every run

`max_steps` of the agent loop, `RUNS_MAX_ATTEMPTS`, the composition `deadline_s`, budgets
reserved per step (`Step.estimated_cost`), `RUNS_MAX_PARALLEL` children, the local model
concurrency bound, and the provider backoff cap. Recovery (`RUNS_MAX_ATTEMPTS`) and
child failures are bounded retries. Waiting for a model provider (`waiting_for_provider`)
is bounded backoff, not a bounded count: the calculated backoff between attempts is capped
at 15 minutes (an executor's own `RetryLater(retry_after_s=…)` can ask for longer, and the
worker waits the larger of the two), and the wait ends at the composition `deadline_s` or on cancel; with no deadline
a root keeps waiting until a provider is allowed. There is no unbounded loop.
