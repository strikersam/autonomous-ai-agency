# ADR: Durable execution engine for long-running agent work

**Status:** Accepted
**Date:** 2026-12-14

## Context

Agency work must survive process death, provider outages and multi-day approval waits,
on hosts that range from a home PC (SQLite, one machine) to a free cloud tier (MongoDB,
512 MB). The repo already has a durable run layer (`packages/runs`): run records and a
lifecycle state machine, a fenced run lease, an operation ledger with reconcilers, durable
approvals, artifacts, a checkpoint mirror, and `Composer` for multi-step compositions.
What it lacked was something that claims a composition and resumes it after a crash.

## Options

| | Native (`packages/runs` + `CompositionWorker`) | Temporal | DBOS |
|---|---|---|---|
| New infrastructure | none | Temporal server + its database (or Temporal Cloud, paid) | Postgres (DBOS needs it; we run Mongo/SQLite) |
| Fits free tier / home PC | yes (SQLite file or the existing Mongo) | heavy for 512 MB; a second always-on service | no Postgres today |
| Replay model | step results are run records; no deterministic replay of code | deterministic replay of workflow code; every LLM call must be an activity | steps checkpointed in Postgres |
| Reuses ledger, approvals, leases, UI | yes | would duplicate all of them (forbidden by the brief) | same |
| Exactly-once side effects | no (nobody can claim it); ledger + reconcile + park | no (activities are at-least-once) | no (same) |
| Migration cost | small, additive | rewrite of orchestration | rewrite of storage |

## Decision

Keep the native engine and finish it: `packages/runs/worker.py` (`CompositionWorker`) claims
runnable composition roots under the existing run lease, installs the fencing token, renews
it, recovers abandoned roots through the existing ledger reconciliation (unknown outcome →
park for a person; `RUNS_MAX_ATTEMPTS` → dead letter), and parks approval and provider
waits without holding a worker. Fleet control lives in the run store (`run_workers`).

## Consequences

- No new service, dependency or database. Works on SQLite across processes on one host and
  on MongoDB across hosts (the latter still unverified against a real MongoDB here).
- No deterministic replay: a step interrupted mid-flight runs again. Steps with external
  effects must go through the ledger (`current_lease()` + `OperationLedger`), as the QA
  publish step does; read-only steps may simply repeat.
- Revisit Temporal if the agency needs cross-region workflows, sub-second timers at volume,
  or a team that already runs Temporal; the run record and ledger would map onto activities.
