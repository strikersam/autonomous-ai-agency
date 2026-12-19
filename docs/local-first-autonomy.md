# Local-first autonomy

The agency can think with models on your own machine, work through specialist agents,
keep its progress in a database, recover after a crash and wait (for a person, or for a
model) without holding anything open, and it does not need a paid AI API to do so.

## Operating modes

| Mode | Storage | Models | Survives a crash | Use |
|---|---|---|---|---|
| Single PC, local only | SQLite file | Ollama / LM Studio on the PC, `local_only` | yes, across processes on that PC, with `RUNS_RECOVERY_ENABLED` on and a worker running | private, no spend |
| Cloud free tier | MongoDB | `local_first_free_cloud` (NVIDIA, Groq, Gemini free tiers) | only with `RUNS_RECOVERY_ENABLED` on (default off) and a worker running; unverified against real MongoDB | always-on without a PC; free tiers may log prompts |
| Hybrid | MongoDB | local PC through a tunnel counts as **remote**; free cloud as fallback | only with `RUNS_RECOVERY_ENABLED` on (default off) and a worker running; unverified against real MongoDB | knowingly not private |
| Explicit paid | any | `explicit_paid` + paid access on | as above | when you choose to spend |
| Demo / tests | memory | any | **no** | never production |

`GET /api/runs/capabilities` reports the backend and whether recovery is cross host, same
host or none; the run page shows "Can it recover" from it.

## Defaults on this branch

| Setting | Default | Why |
|---|---|---|
| `PROVIDER_PRIVACY_MODE` | `local_first_free_cloud` | local models first, then verified free cloud tiers, never paid; choose `local_only` to keep everything on your local network (locality is read from the host name without resolving it: use names your own DNS or container network controls; see `docs/runbooks/local-model-setup.md`) |
| paid access (`ALLOW_PAID_BRAIN`) | off | no silent spend; `explicit_paid` alone does not enable it |
| `ORCHESTRATOR_QUEUE_DURABLE` | **on** (was off) | issue #2036 acceptance met: 14 findings fixed with tests, verifier PASS+NOTES (PR #2075) |
| `RUNS_RECOVERY_ENABLED` | off (unchanged) | MongoDB recovery is unverified against a real MongoDB; turn on for SQLite hosts |
| `AGENT_REPLAY_GUARD_ENABLED` | off (unchanged) | no new evidence either way on this branch |
| `RUNS_COMPOSITION_WORKER_ENABLED` | off (new) | opt in per host |
| `RUNS_DURABLE_APPROVALS`, `RUNS_LEDGER_ENABLED` | on (unchanged) | |

## Where to read more

- Audit and gap matrix: `docs/research/local-first-durable-agency-audit.md`
- How a long run works: `docs/architecture/long-running-agents.md`
- Setup: `docs/runbooks/local-model-setup.md`; operations: `docs/runbooks/worker-recovery.md`,
  `docs/runbooks/provider-failover.md`, `docs/runbooks/durable-runs.md`

## A2A (agent to agent protocol): evaluated, not implemented

The brief allows an optional A2A adapter only for a real interoperability need. None was
found: every agent the agency runs is reached through its own runtime adapters
(`runtimes/adapters/`) and the run layer, the dashboard and Telegram talk to the backend
API, and no external agent system in the repo or its issues needs to call agency agents.
An A2A endpoint would be a new unauthenticated-by-design surface to secure for no caller.
Revisit when a named external system needs to delegate tasks to agency agents; the adapter
would then map an A2A task onto `POST /api/runs` (or a composition submit) and its status
onto run events, behind a feature flag.
