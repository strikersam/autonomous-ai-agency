# Durable runs: operating runbook

Audience: the operator on call. Scope: the run layer in `packages/runs/` (plan:
`docs/plans/2026-11-14-enterprise-reliability-durable-execution-plan.md`). Every
statement below names the test or file that backs it; anything not exercised in
the sandbox is marked **unverified**.

## 1. What a run is

A run is the durable record (`RunRecord`, collection `runs`) of one unit of work.
The task path writes one per dispatch; the composer (`packages/runs/composer.py`)
writes a root run and one child run per step. Events, operations, artifacts,
approvals and idempotency keys live in their own collections (`run_events`,
`run_operations`, `run_artifacts`, `run_approvals`, `run_idempotency`). All are
additive; old tasks simply have no run.

## 2. States

`created`, `queued`, `starting`, `running`, `waiting_for_agent`,
`waiting_for_approval`, `retrying`, `recovering`, `verifying` are live.
`succeeded`, `failed`, `cancelled`, `timed_out`, `dead_letter` are terminal.
Legal moves are the `run` lifecycle (`python scripts/lifecycles.py check`); an
illegal move is refused and never silently applied.

| State | Meaning | What to do |
|---|---|---|
| `queued` | waiting for a worker | nothing; check the dispatcher if it stays |
| `running` | a worker holds the lease and renews it | nothing |
| `waiting_for_approval` | parked at an approval step, or at an operation whose outcome is unknown after a crash | a person decides (section 6) |
| `recovering` | a worker shut down cleanly (SIGTERM) and released the run | recovery or the next dispatch resumes it |
| `dead_letter` | `RUNS_MAX_ATTEMPTS` crashes | read the events, fix the cause, then `POST /api/runs/{id}/retry` |

## 3. Recovery

A worker holds a lease on the task (TTL `RUNS_LEASE_TTL_SEC`, renewed every
`RUNS_LEASE_RENEW_SEC`) and every write carries its fencing token. If the worker
dies, the lease expires and the recovery tick (`RUNS_RECOVERY_TICK_SEC`, in the
dispatcher loop) takes the run over with a higher token: the dead worker's late
write is rejected. Operations that had started are reconciled against the outside
world before the run resumes; an unknown outcome parks the run for a person.
Switch: `RUNS_RECOVERY_ENABLED` (default `false`). Proven by
`test_scenario_07`, `test_scenario_08`, `test_scenario_09`, `test_scenario_11`
(`tests/reliability/`) and `tests/test_runs_recovery.py`.

Capabilities by backend (`GET /api/runs/capabilities`, decision D5):

| Backend | Recovery | Lease shared across processes |
|---|---|---|
| MongoDB | across workers and hosts | yes (**unverified** against a real MongoDB here; the suite uses the hermetic Motor fake) |
| SQLite file | across processes on one host | yes (tested with two connections on one file) |
| memory | none | no (a restart loses the runs) |

## 3b. Compositions (multi-step workflows)

`packages/runs/worker.py` (`CompositionWorker`) runs `Composer` compositions: it claims a root
under the run lease, fences the composer with the token, renews the lease, recovers an
abandoned root (with `RUNS_RECOVERY_ENABLED`), and parks approval and provider waits without
holding a worker. Turn it on per host with `RUNS_COMPOSITION_WORKER_ENABLED`; control it with
`GET/POST /api/runs/workers[/command]`; decide step approvals with
`POST /api/runs/{id}/approvals/{approval_id}`. Details and the kill-and-recover demo:
`docs/runbooks/worker-recovery.md`, `docs/architecture/long-running-agents.md`.

## 3a. Durable orchestrator queue

`services/orchestrator_queue.py` keeps pending work in memory because it holds
callables. With `ORCHESTRATOR_QUEUE_DURABLE` on (live control; on by default since the issue #2036 findings were fixed and verified in PR #2075) it also stores
the intent, in `services/orchestrator_queue_durable.py`:

- **Enqueue** writes a `RunRecord` (same `run_id`, `initiated_by = system:orchestrator-queue`,
  state `queued`, `dispatch = {kind, payload}` redacted JSON) and takes the run lease
  `run:<run_id>`. The queue renews its leases every `RUNS_LEASE_RENEW_SEC`.
- **Execution** moves the run `running`, then `succeeded` or `failed` (fenced by the
  lease token). A cancelled entry (process stop) stays `running` and its lease is released.
- **Start up** (`OrchestratorQueue.start()`, and every renew interval) finds queue-owned
  runs in `queued` or `running` whose lease is free, takes the lease (a new, higher token,
  so two processes cannot both re-dispatch one entry), rebuilds the call from the job
  kind registry and queues it again. An orphaned `running` entry counts an attempt
  and is failed `redispatch_attempts_exhausted` past `RUNS_MAX_ATTEMPTS`.
- **Job kinds** are registered with `register_job_kind`; the supervisor registers
  `workflow_execute` (`orchestrator.execute(request, resume_run_id=run_id)`, which resumes
  from checkpoints). The supervisor and `approve_async` pass it as `durable_job=`.
- **Loss is never silent.** An entry with no descriptor (a bare callable), an unregistered
  kind or a payload that no longer validates is marked `failed`, reason `lost_on_restart`,
  with a `lost_on_restart` run event.

Limits: the payload is redacted, so secrets in it are not restored, and the request's
`github_token` is never stored (a re-dispatched run acts without the caller's token);
`enqueue_and_wait` entries are not durable (a waiting caller dies with the process);
the in-memory concurrency semaphore is per process, so total concurrency across
processes is the sum of their limits; a crash is picked up once the dead process's
lease expires (`RUNS_LEASE_TTL_SEC`), a graceful stop at once. Only the queue's own
re-dispatch is covered. `backend/server.py` awaits `start_orchestrator_queue()` at startup, so
re-dispatch begins when the server starts. After a restart, check the startup log for the
INFO line `Startup: orchestrator queue started`. If it is absent, either the start raised
(its only trace is the DEBUG line `Startup: orchestrator queue start skipped`, so raise the
log level to see it) or startup stopped before that step.

**Lease loss and jobs that ignore cancellation.** The queue renews its leases every
`RUNS_LEASE_RENEW_SEC`. A lease that was taken over, or that could not be renewed for
`RUNS_LEASE_TTL_SEC` minus one renew interval (renewal errors count), is treated as lost:
the process forgets its token (its fenced ledger writes fail) and cancels the local task,
before another process can take the run over. Cancellation only reaches code that awaits.
A job that ignores it (a blocking call, a swallowed `CancelledError`) can still produce side
effects after the takeover, and the ledger fence does not stop them. Such a job must call
`OrchestratorQueue.still_owns(run_id)` (module level: `services.orchestrator_queue.still_owns`)
at every side-effect boundary (before a push, a deploy call, a message, a file write outside the
workspace) and stop when it returns `False`. The check is synchronous and does no I/O; it is
true only while the lease was renewed less than TTL minus one renew interval ago. It narrows the
window, it does not close it: a side effect already in flight when the lease is lost completes.
Renewals of all held leases run concurrently, each bounded by one renew interval, and a lost lease
cancels its own task as soon as that renewal settles. **The queue does not guarantee against
duplicate external side effects for a job that ignores cancellation.** The ledger fences only its
own writes; a job whose destination (a push, a deploy, a message, an external API) must not see the
same effect twice needs destination side fencing or idempotency keys, which the queue does not
provide.
Proven by `test_failing_renewals_cancel_the_local_task_before_the_lease_expires` and
`test_still_owns_is_true_while_renewals_succeed_and_false_for_unknown_runs`.

**A finished run whose outcome could not be written.** The outcome is first written as a
`completion` marker on the run record (one fenced update), then the state moves. If the store
refuses the write, `stop()` and the lease loop retry it and keep the lease; another process that
finds a marker settles it instead of re-dispatching the job. If the store stays down longer than
`RUNS_LEASE_TTL_SEC` the lease lapses and the job may run again (unverified against a real store
outage).

**Recovered workflows.** An orphaned `running` `workflow_execute` whose checkpoint cannot be
loaded is failed (`error: CheckpointUnavailable`) rather than restarted blank; a run that died
before its first checkpoint is failed the same way and can be retried by hand.

**Store outage fails closed.** With `ORCHESTRATOR_QUEUE_DURABLE` on, a run store or lease
error during enqueue means the job is not started: `enqueue` returns `False` (a warning is
logged, nothing is emitted as success) and the supervisor or restore path retries later. A
store outage therefore pauses new orchestrator work rather than risking a double run. With the
flag off the queue is the old in-memory one and does not consult the store.

**Retrying a failed run** is a real claim: under the lease the record moves `failed` to
`queued` (compare and set on the state, attempt bumped, a `retry_claimed` event), so when two
instances retry the same run only one wins and the other is refused.

**Abandoning a stuck run** (`OrchestratorQueue.abandon_active`) acts only on a task of this
process, and only if the store accepts the fenced `failed` update; the supervisor never marks a
run failed without that. A run held by another instance is not touched: it ends by lease
expiry and the restart re-dispatch path.
## 3b. Who can see a run

Runs are scoped to their **owner**, not to the company. Another user, including a
teammate in the same company, gets `404` on every `/api/runs/{id}` route and an empty
list; admins see every run in every company. This is a deliberate policy (operator
decision, 2026-11-22), proven by `test_isolation_is_per_owner_across_and_within_companies`
in `tests/test_runs_api.py` and scenario 22 in `tests/reliability/`. Sharing runs inside a
company or limiting admins to their own company would be a policy change, not a fix.

## 4. Cancel, kill switch, caps

* Cancel: `POST /api/runs/{id}/cancel`. A queued or waiting run is cancelled at
  once; a running one stops at the worker's next heartbeat. For a composition the
  cancel reaches every descendant (`test_scenario_14`, `test_scenario_19`).
* Kill switch: `AGENCY_KILL_SWITCH=true` (also under Settings, Platform controls).
  The composer and the recovery tick stop; running children are cancelled within one
  poll (`test_scenario_20`); the task path stops within one lease renewal
  (`tests/test_runs_budget.py::test_kill_switch_during_an_active_run_stops_it_within_one_heartbeat`).
  Only a person turns it off.
* Caps (live controls): `RUNS_MAX_CHILDREN` per parent, `RUNS_MAX_DEPTH` of the tree,
  `RUNS_MAX_PARALLEL` children at once. A refused spawn writes a `spawn_refused`
  event and fails that step.
* Deadline: a composition's `deadline_s` ends it `timed_out` and cancels the
  outstanding children (`test_scenario_04`).

## 5. Budgets

A root run may carry `budget` (`max_cost_usd`, `max_tokens`, `max_steps`). Every
child charges the root. With a cost cap the composer reserves each child's
estimated cost before it starts, so parallel children cannot overspend; a child
that does not fit is cancelled with a `budget_exhausted` event and the
composition ends `failed` (`test_scenario_21`, `tests/test_runs_composer_phase4_fixes.py`).

**Honest bound.** A child's cost is only known when it ends, so an admitted child can
still cost more than it reserved. The ledger is never clamped: each child charges its
true cost to the root and to its own run record (`spent_micro_usd`). Overspend is
bounded by the in flight children's excess over their reservations, recorded
truthfully; each excess is an `overspend` event, and admissions stop at the first one.
When true spend exceeds `max_cost_usd` the root ends `failed` (`budget_exhausted
(max_cost_usd)`), not `succeeded`, and outstanding children are cancelled. Estimates
that are correct still let every child that fits run; budgets without a cap are
unaffected.

## 6. Approvals

An approval step parks the parent in `waiting_for_approval`
(`Composer.approve` then `run` resumes it: `test_scenario_15`). A durable
approval (`packages/runs/approvals.py`, `RUNS_DURABLE_APPROVALS`) binds one run,
one action hash and one target; changing either invalidates it; a pending request
past its expiry is `expired` and can no longer be approved (`test_scenario_16`).
A release, deploy or merge must pass `require_release_approval`; agents never
merge (`agent/autonomy_gate.py`) (`test_scenario_24`). **Limitation:** deciding an
approval is a Python call (`RunApprovals.decide`); there is no HTTP route for it
yet (section 9).

## 7. Artifacts and redaction

`ArtifactStore.put` redacts text before hashing and storing, refuses a binary
artifact containing a secret pattern, and enforces `RUNS_ARTIFACT_MAX_BYTES`.
Reads verify the sha256; a mismatch is a `409` from the API. Events, approvals,
artifact metadata and span attributes are redacted at their single write point
(`test_scenario_23`). Artifacts live in the storage backend, so they survive a
container replacement on MongoDB or SQLite and not on the memory backend.

## 8. Reference workflows

`packages/runs/reference_workflows/` holds three fixture driven compositions
(no network, no LLM) used as smoke tests of the platform:
A `BugToPrWorkflow` (ends parked at human approval, never merges or deploys),
B `QaInvestigationWorkflow` (typed `QualityReport`), C `QaFanoutWorkflow`
(parallel, tolerates one failed agent). Tests: `tests/test_reference_workflows.py`.

## 9. Troubleshooting

| Symptom | Likely cause | Check |
|---|---|---|
| A run stays `running` after a deploy | worker killed without releasing | `GET /api/runs/{id}/events`; is `RUNS_RECOVERY_ENABLED` on; is the lease expired (`RUNS_LEASE_TTL_SEC`) |
| Run parked `waiting_for_approval`, reason `uncertain_side_effect` | a push or PR was in flight at the crash | check the remote by hand, then approve or retry; never repeat blindly |
| `409` reading an artifact | stored content fails its hash | treat as tampering or corruption; the artifact is not served |
| Spawn refused | child or depth cap | `spawn_refused` event names the cap |
| Recovery does nothing | memory backend, kill switch on, or recovery off | `GET /api/runs/capabilities` (`recovery`, `recovery_enabled`) |
| Everything blocked at release | `RUNS_DURABLE_APPROVALS` off, or no matching approval | by design: off means nothing is approved |

Known gaps: composer and approval decisions are not exposed over HTTP; the
`@pytest.mark.live` test needs `NVIDIA_API_KEY` and was not run here.
