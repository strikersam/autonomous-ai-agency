<div align="center">

<img src="docs/assets/sam-logo.svg" alt="SAM, the face of Autonomous AI Agency" width="160" />

# Autonomous AI Agency

### An AI company that runs itself, on your servers.

**Paste a website URL and get a CTO-grade audit in minutes. Then a CEO agent and a fleet of
specialists get to work: they plan, write code, test it, and open PRs, around the clock.
Verified work merges itself; anything that looks like spending waits for your approval.**

Self-hosted · MIT · Your servers, your models, your data

[![Version](https://img.shields.io/badge/version-6.0.0-blue.svg)](https://github.com/strikersam/autonomous-ai-agency/releases/tag/v6.0.0)
[![CI](https://github.com/strikersam/autonomous-ai-agency/actions/workflows/ci.yml/badge.svg)](https://github.com/strikersam/autonomous-ai-agency/actions/workflows/ci.yml)
[![Deploy](https://github.com/strikersam/autonomous-ai-agency/actions/workflows/deploy-cloudflare.yml/badge.svg)](https://github.com/strikersam/autonomous-ai-agency/actions/workflows/deploy-cloudflare.yml)
[![Python](https://img.shields.io/badge/python-3.13-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

**[▶ Try it live, free](https://autonomous-ai-agency.strikersam.workers.dev/) · [⚡ Run it in one command](#-run-it-in-one-command) · [🤪 Meet SAM](#-meet-sam) · [🧰 Agency Harness](harness/README.md) · [🔬 See the proof](proof/README.md) · [💬 Get help](#need-assistance)**

<a href="artifacts/brag/brag.mp4"><img src="artifacts/brag/preview.gif" alt="Autonomous AI Agency feature tour preview: paste a URL, get a CTO-grade audit, and run a specialist fleet 24×7 on your own hardware." width="760" /></a>

_▶ **[Watch the full 64 s feature tour](artifacts/brag/brag.mp4)**: paste a URL → stack scan → audit → specialist fleet → plan, execute, verify → spec approval → 24×7 → failover → lessons → meet SAM → autonomy on a leash → what's next. Recorded before v6: verified work now merges itself._

</div>

---

## What's New

| Date | Change |
|------|--------|
| 2027-01-01 | **The Doctor fix "clear cooldowns" works** — it failed on every call; it now lets resting AI providers be tried again at once. |
| 2026-12-31 | **Agency pull requests no longer pile up** — each open issue is worked on once, item by item; finished pull requests are always verified, dead ones are closed with the reason, and new work waits while five are open (`AGENCY_MAX_OPEN_PRS`). |
| 2026-12-27 | **Database passwords stay out of the server log** — the Redis address is masked at startup, and masking now also covers passwords that contain `/` or `@`. |
| 2026-12-27 | **The Doctor deep scan shows the provider chain and the company graph** — both sections always returned an import error; they now report the configured providers with their cooldown state, and the number of companies. |
| 2026-12-26 | **Agents' GitHub branch and pull request tools work** — when an agent uses its GitHub tools to create a branch or open a pull request, the request now reaches GitHub; before, every such call failed. |
| 2026-12-26 | **v6.0.0** — the agency works on its own: verified pull requests merge themselves, useful ideas get built, and one switch turns it off. The dashboard moved to `/v6` (old links redirect). See the [release notes](docs/releases/v6.0.0.md). |
| 2026-12-25 | **Reject in Telegram works for workflows** — tapping Reject on a workflow approval now cancels the run and confirms it; before, the button did nothing and the run kept waiting. |
| 2026-12-19 | **Cloud deploys answer again** — the inference privacy mode now defaults to *Local first + free cloud*. The old *Local only* default refused every model call on a hosted backend with no local model, so tasks never finished. *Local only* is still one click away in Platform controls. |
| 2026-12-18 | **Crash recovery you can finish by hand** — a run paused because a side effect may or may not have happened can now be resolved by an admin (`POST /api/runs/{run_id}/operations/{op_id}/resolve`); recovery waits for an operation's deadline before asking. Telegram messages and bounty GitHub writes sent inside a run are not repeated after a crash, a finished step's token use is still charged if the worker stops first, and the Doctor reports whether runs survive a restart. See [worker-recovery.md](docs/runbooks/worker-recovery.md). |
| 2026-12-18 | **Failed LLM calls show as failed in traces** — when tracing is on, a routed LLM call that fails now marks its `llm.chat` span as an error with the error type, so dashboards can count failures. |
| 2026-12-14 | **Workflow verification works again** — CRISPY workflow slices are now checked by actually running their verify commands; a missing import had made every slice fail verification. |
| 2026-12-14 | **Local-first, crash-proof agency** — model calls stay on your machine by default (`PROVIDER_PRIVACY_MODE=local_only`; free cloud and paid are explicit choices, see [docs/local-first-autonomy.md](docs/local-first-autonomy.md)). Multi-step workflows run under a lease and can continue on another worker after a crash (automatic takeover is off by default: set `RUNS_RECOVERY_ENABLED=true`); `python scripts/demo_durable_qa.py run` kills a real worker mid-run and shows the run finish without repeating its side effect. **Cloud deploys without a local model must set `PROVIDER_PRIVACY_MODE=local_first_free_cloud`.** |
| 2026-12-08 | **Per-folder review policies** — the agent's PR judge now also reads `REVIEW.md` files in the folders above each changed file, not just the repository root, so per-package review rules apply. |
| 2026-12-05 | **Honest Telegram approvals** — if a workflow approval tapped in Telegram cannot be saved, the message now says so and brings the Approve/Reject buttons back instead of claiming "Approved". |
| 2026-11-30 | **Claude Haiku 5.5 routing + Sonnet 4.5 retirement** — `claude-haiku-5-5` added to the anthropic and aerolink routing candidates ($0.10/$0.50/MTok, 1M context). `claude-sonnet-4-5` retired today; `emergent-anthropic` now defaults to `claude-sonnet-5-5`. |
| 2026-11-16 | **Claude Fable 5.2 & Mythos 5.2** — both models added to the routing catalogue. Fable 5.2 is now the preferred Fable variant at $8/$40/MTok (~20 % cheaper than Fable 5.1). Request as `claude-fable-5-2` via any provider that holds an Anthropic key. |
| 2026-11-15 | **Durable runs** — task executions survive process restarts; a recovered run will not repeat a git push or PR creation. |
| 2026-11-15 | **Brain failover now stays deep** — a 429 on one NVIDIA model no longer cools the whole NVIDIA key. Providers that need funds are quarantined for 24 h and retry automatically. |
| 2026-11-12 | **Per-role reasoning effort** — planner and judge get more thinking time; executor and verifier run at medium effort. |
| 2026-11-12 | **Bedrock kill switch** (default on) — prevents unplanned AWS spend. |

---

## In 30 seconds

| | |
|---|---|
| 🔎 **It reads your business** | Paste a URL. It scans the stack and runs a deterministic SEO / GEO / AIO / security audit with a 0–100 score and every finding priced. |
| 🏢 **It staffs itself** | It provisions the specialist agents that business needs, coordinated by a CEO agent with a C-suite advisory board (CFO, CSO, COO, CMO, CPO, Counsel). |
| 🛠 **It ships, and checks its own work** | Every change goes through plan → execute → verify. It byte-compiles and runs the tests before accepting a step. An LLM grading its own diff doesn't count. |
| 🧯 **It fixes itself, and learns** | Errors on the dashboard become fix tasks automatically. Failures turn into lessons the planner reads next time. Every hour it mines its own sessions for failures that keep repeating and files them as improvements. The CEO stops repeating directives that keep failing. |
| 🏠 **It thinks locally and survives crashes** | Your own models come first (Ollama, LM Studio, vLLM); free cloud providers whose keys you added step in when they cannot answer, and paid providers stay off unless you choose them. Set `PROVIDER_PRIVACY_MODE=local_only` to keep every language model call on your machine. Long workflows keep their progress in the database, wait for approvals or models without holding a worker, and, with `RUNS_RECOVERY_ENABLED` on, continue on another worker after a crash without repeating a side effect. |
| 🛡 **It stays on a leash** | Approval gates, a kill switch, per-agent daily spend caps, a canary credential, a policy engine and an audit trail. No agent PR merges itself without green CI and an independent verifier's pass, and one switch (`AGENCY_FULL_AUTONOMY`) turns self-merging off. |
| 🤪 **It has a face** | **SAM**, a googly-eyed little creature, floats in the corner of every screen. Tell it what to do and it runs the agency. |

---

## 🤪 Meet SAM

<img src="docs/assets/sam-logo.svg" alt="SAM" width="96" align="right" />

SAM (System Autonomy Manager) is the googly-eyed avatar in the corner of every screen and your
one-tap line to the agency. Type or speak to it: "brief me", "create a task to add dark mode to
billing", "triage the queue", "fix the alerts", or anything else in plain English. Commands that
create or approve work run as deterministic code, and loosening a safety control waits for your
**Confirm** tap. Realtime voice runs over [LiveKit](docs/SAM_VOICE_LIVEKIT.md). SAM is on for
admins by default (Settings → Platform controls → Integrations).

---

## ⚡ Run it in one command

No cloud account, no database server, no Docker. SQLite storage, the dashboard, and the 24×7
autonomy loops all run in one process.

```bash
git clone https://github.com/strikersam/autonomous-ai-agency.git
cd autonomous-ai-agency
./scripts/quickstart.sh          # or: make up
```

Open **http://localhost:8001/** and sign in with the credentials the script prints. The script is
idempotent: it writes a local `.env` with safe defaults, sets up a virtualenv, builds the
dashboard and launches everything. First run takes a few minutes; after that it starts in seconds.

> **Give it a brain.** By default a local model is tried first, then verified free cloud
> tiers, never paid (`PROVIDER_PRIVACY_MODE=local_first_free_cloud`; `local_only` keeps
> everything on this machine). Either run a local model, private and free:
> `ollama pull qwen2.5-coder:7b` and `OLLAMA_BASE=http://127.0.0.1:11434` in `.env`
> ([local model guide](docs/runbooks/local-model-setup.md)); or use a free cloud tier with no GPU:
> `NVIDIA_API_KEY=nvapi-...` ([free key](https://build.nvidia.com)) in `.env`. Restart after either. Docker Compose,
> hosted deploys and troubleshooting: **[docs/local-setup.md](docs/local-setup.md)**.

**Requirements:** Python 3.11+ and Node 20+ (Node only builds the UI; `--api-only` skips it).
Optional: [Ollama](https://ollama.com) or another local model server for private inference.

---

## How it works

```mermaid
flowchart LR
    U([You / SAM]) -->|goal or URL| CEO[CEO agent]
    A[Audit + stack scan] --> CEO
    AL[Alerts bell] -->|auto fix tasks| CEO
    CEO -->|directives| Q[(Task queue)]
    Q --> P[Planner]
    P --> E[Executor]
    E --> V{Verifier<br/>compile + tests}
    V -->|fail| E
    V -->|pass| PR[Pull request]
    PR -->|CI green + verifier pass| SHIP([Shipped])
    V -.lessons.-> P
    Q -.spending.-> G{{Your approval}}
    G --> P
```

1. **Work comes in** from you (dashboard, SAM, Telegram, a quick note from your phone), from the audit, from the alerts bell, or from the CEO's own 24×7 assessment cycle.
2. **The CEO decides**, grounded in live state, its own past decisions, and C-suite advice for business questions. It drops directives that keep failing.
3. **Specialists execute** through the plan → execute → verify loop, on whichever of a dozen runtimes fits (internal agent, Hermes, goose, aider, OpenHands, OpenCode, Claude Code, E2B, Docker, and more).
4. **Every LLM call** goes through one router. It tries local models first and fails over only to the providers your privacy mode allows: local first then free cloud tiers (default), local only, or explicit paid. When nothing allowed is reachable, durable work waits instead of reaching for a paid model.
5. **Long work is durable.** Every unit of work is a run record in SQLite or MongoDB. Multi-step workflows run under a lease with a fencing token, side effects are recorded in an operation ledger, and when a worker dies another one can take the run over, reusing finished steps (off by default: `RUNS_RECOVERY_ENABLED`). An outcome it cannot confirm is parked for you, never guessed, and you resolve it from the API once you have checked. Messages and GitHub writes made inside a run are recorded too, so a recovered run does not send them twice. See [long-running agents](docs/architecture/long-running-agents.md).
6. **Verified work merges itself.** A PR merges when CI is green and the independent verifier passed its latest commit; PRs touching protected paths (`config/autonomy.yaml`) are labelled `needs-human`. A reviewer checks deploy tasks first (you do with full autonomy off), but a merge goes live by itself where your hosting deploys the main branch. Work that looks like it spends money, touches secrets or access, or deletes data is held before it runs. Spending waits for you; the review autopilot decides on the rest while it and `AGENCY_FULL_AUTONOMY` are on, and you do otherwise.

The full change history is in [docs/changelog.md](docs/changelog.md).

---

## 🧰 The Agency Harness

Everything that makes the agents behave, packaged so you can use it **without** running the
agency: 70+ skills, subagents, slash commands, the agent-discipline rules, MCP connector setup
and the autonomous-loop pattern. It lives in [**`harness/`**](harness/README.md) and installs
into any repo:

```bash
./harness/install.sh /path/to/your-repo          # copies; add --link to symlink
```

Works with Claude Code, Codex, Cursor and Gemini CLI.

---

## Repository map

| Path | What's there |
|---|---|
| [`harness/`](harness/README.md) | Reusable, open-source-ready agent harness: skills, subagents, commands, rules, connectors |
| `proxy.py`, `handlers/`, `router/`, `packages/` | The AI gateway: OpenAI / Anthropic / Ollama surfaces, auth, model routing, provider failover |
| `agent/`, `agents/`, `services/`, `tasks/`, `workflow/`, `runtimes/` | The agency: CEO, specialists, plan → execute → verify loop, task queue, agent runtimes |
| `backend/`, `frontend/` | Dashboard API (FastAPI) and React dashboard |
| `config/` | Model catalogue, providers, agent policy, sandbox profiles |
| `loops/`, `.github/workflows/` | The autonomous loop fleet and its registry |
| `docs/` | Guides, runbooks, ADRs ([index](docs/README.md)) |
| `scripts/`, `tests/`, `evals/` | Tooling, the pytest suite, agent evals |
| `deploy/`, `docker/`, `Dockerfile*`, `render.yaml` | Deployment (Helm, Docker, Altare, Render, Cloudflare) |
| [`scripts/local/`](scripts/local/) | Local launchers (`start_server.sh` / `.ps1`, proxy, Ollama, tunnels, Claude Code setup); `install.sh` / `install.ps1` stay at the root |

---

## What it does

| Area | Highlights | More |
|---|---|---|
| **AI gateway** | Drop-in OpenAI `/v1/*`, Anthropic `/v1/messages` and Ollama `/api/*`; local-first, task-aware routing with failover within the privacy mode you choose; token quotas, PII/secret sanitiser and honest per-call cost tracking | [model-routing.md](docs/model-routing.md) · [api-surfaces.md](docs/api-surfaces.md) |
| **The agency** | URL → onboarding, a CEO agent with a C-suite advisory board, specialists on a dozen runtimes, self-healing from its own errors, zero-key web reach, WSJF portfolio | [platform-guide.md](docs/platform-guide.md) · [features.md](docs/features.md) |
| **Audit engine** | Deterministic SEO / GEO / AIO / security audit with a 0–100 score, priced findings, a PDF report and Screaming-Frog-compatible CSVs | [seo-audit.md](docs/seo-audit.md) · [proof/audits/](proof/audits/) |
| **Durable execution** | Run records, leases with fencing, an operation ledger, bound approvals, checkpoints and crash recovery across worker processes; resolve an uncertain side effect by hand; pause, resume or drain workers from the dashboard; the Doctor shows whether runs survive a restart | [durable-runs.md](docs/runbooks/durable-runs.md) · [worker-recovery.md](docs/runbooks/worker-recovery.md) |
| **Local inference** | Detects local model servers, lists installed and loaded models with their capabilities and context length, recommends a model per role from your RAM, and never downloads one by itself | [local-model-setup.md](docs/runbooks/local-model-setup.md) · [local-first-autonomy.md](docs/local-first-autonomy.md) |
| **Interfaces** | React dashboard, SAM voice, Telegram, GitHub, and any OpenAI-compatible client including Claude Code | [claude-code-setup.md](docs/claude-code-setup.md) · [telegram-bot.md](docs/telegram-bot.md) |

Try the audit on its own, no signup and read-only:

```bash
pip install -r requirements.txt
PYTHONPATH=. python scripts/run_seo_audit.py --website-url https://yourcompany.com --output-dir ./my-audit
```

---

## Autonomy with a leash

No agent PR merges itself without green CI and an independent verifier's pass on its latest commit, PRs touching protected paths wait for a human, deploy tasks and external messages are checked by a reviewer first, or by you with full autonomy off (a merge still goes live by itself where your hosting deploys the main branch), and anything that looks like spending waits for your approval. Work on secrets, access and deletions is held until the automatic reviewer allows it, or until you do while full autonomy or that reviewer is off. On top of that:

| Guardrail | Where |
|---|---|
| **Kill switch** halts all autonomous work, mid-run included, and reaches separate worker processes within 15 s while the control store is readable | `AGENCY_KILL_SWITCH` |
| **Privacy mode** decides where a prompt may go; unknown values fail closed to local only | `PROVIDER_PRIVACY_MODE` |
| **Worker control**: pause, resume or drain every composition worker or one, admin only. Resume lifts a pause or drain on those workers; it does not restart a stopped process or a drained worker that has exited | Runs screen → Workers · `POST /api/runs/workers/command` |
| **Per-agent daily caps** in dollars and tokens | `AGENT_DAILY_USD_CAP` · `AGENT_DAILY_KTOKENS_CAP` |
| **Canary credential** that blocks and alerts on a leak | `AGENCY_CANARY_ENABLED` |
| **Policy engine** over tools, filesystem, network, shell, GitHub, MCP and more | [`config/agent_policy.yaml`](config/agent_policy.yaml) |
| **Approval gates** with a TTL; expiry denies; workflow approvals are bound to the exact outputs they approve, and go stale when those change | [`packages/governance/approvals.py`](packages/governance/approvals.py) |
| **Hardened sandboxes**: no capabilities, non-root, read-only rootfs, no network by default | [`config/sandbox_profiles.yaml`](config/sandbox_profiles.yaml) |
| **Audit trail** with agent identity on every action, secrets redacted | [`packages/governance/`](packages/governance/) |

Governance ships in observe mode: rules are evaluated and logged, and nothing is blocked until
you switch to enforcement. Guide and threat model: [docs/governance/](docs/governance/README.md).

**Models.** By default no prompt leaves your local network: only local endpoints (Ollama,
LM Studio, vLLM, LocalAI on loopback or a private-network address) are called; a model
server elsewhere on your LAN counts as local, a tunnel does not. Locality is read from the host
name without resolving it, so use names your own DNS or container network controls (see
[local model setup](docs/runbooks/local-model-setup.md)). `local_first_free_cloud` adds free cloud tiers (NVIDIA NIM, Groq,
Gemini), which may log prompts; `explicit_paid` plus paid access adds Claude, OpenAI, Bedrock
and the rest. Each provider's billing class and when it was checked are in
[`config/llm/billing.yaml`](config/llm/billing.yaml). The free sandbox runs on free cloud
tiers; it shows the loop end to end, not production quality.

---

## Don't trust it, check the proof

Most "autonomous agent" projects show you a demo video. Here are artifacts instead:

| Proof | What it shows |
|---|---|
| [**This repo is maintained by its own agents**](proof/agent-built.md) | A large share of the merged pull requests here were opened by AI agent sessions: self-healing systems, provider failover, CI hardening, releases. It's the public commit history, and one GitHub search verifies it. |
| [**Real audit output**](proof/audits/) | The audit engine run against this project's own site. Findings, scores and the agent delegation plan are committed unedited, including our own imperfect score. |
| [**Kill a worker, watch the run finish**](docs/runbooks/worker-recovery.md#demonstration-real-processes) | `python scripts/demo_durable_qa.py run --mode local --auto-approve` runs a QA investigation on your local model, hard-kills the worker process mid model call, and shows a second process finish the run: finished steps not repeated, the report published exactly once. `--mode deterministic` runs it without a model, labelled as such. |
| [**24-hour live sandbox**](https://autonomous-ai-agency.strikersam.workers.dev/) | Onboard any site, watch specialists get provisioned, talk to the CEO agent. It resets every 24 hours. No signup wall. |

---

## Screens

<details>
<summary>Dashboard screenshots (captured from a live deployment)</summary>

Regenerate with `python scripts/capture_screens.py`, then `python scripts/sync_readme_gallery.py`.

<!-- README_UI_GALLERY:START -->
### 💬 Chat — unified assistant

Talk to the CEO agent directly; it decomposes goals and routes work to the right specialists.

<p align="center"><img src="docs/screenshots/v5/chat.png" width="92%" alt="💬 Chat — unified assistant"/></p>

### 📊 Dashboard — system overview

Live agent health, recent activity, and system metrics at a glance.

<p align="center"><img src="docs/screenshots/v5/dashboard.png" width="92%" alt="📊 Dashboard — system overview"/></p>

### 🗂 Tasks — job lifecycle board

Every AI job made visible: waiting, running, blocked, in review, or done.

<p align="center"><img src="docs/screenshots/v5/tasks.png" width="92%" alt="🗂 Tasks — job lifecycle board"/></p>

### 🤖 Agents — autonomous team

Your specialist roster — each with its own model, runtime, specialty, and guardrails.

<p align="center"><img src="docs/screenshots/v5/agents.png" width="92%" alt="🤖 Agents — autonomous team"/></p>

### 🗓 Schedules — autopilot jobs

Recurring and scheduled autonomous work.

<p align="center"><img src="docs/screenshots/v5/schedules.png" width="92%" alt="🗓 Schedules — autopilot jobs"/></p>

### ⚡ Skills — agentic capabilities

Reusable runtime skills bound to specialists.

<p align="center"><img src="docs/screenshots/v5/skills.png" width="92%" alt="⚡ Skills — agentic capabilities"/></p>

### 🎯 Portfolio — WSJF roadmap

Prioritised initiatives, sprints, and agile health.

<p align="center"><img src="docs/screenshots/v5/portfolio.png" width="92%" alt="🎯 Portfolio — WSJF roadmap"/></p>

### 📈 Intelligence — trends & competitors

Trend and competitor signals scoped to each onboarded company's stack.

<p align="center"><img src="docs/screenshots/v5/intelligence.png" width="92%" alt="📈 Intelligence — trends & competitors"/></p>

### 📚 Knowledge — docs & sources

Wiki pages, source material, and reusable context — your team's memory.

<p align="center"><img src="docs/screenshots/v5/knowledge.png" width="92%" alt="📚 Knowledge — docs & sources"/></p>

### 🔌 Providers — models, Ollama & MCP

Connect free/cloud/local AI sources and choose which models are available.

<p align="center"><img src="docs/screenshots/v5/providers.png" width="92%" alt="🔌 Providers — models, Ollama & MCP"/></p>

### 🔭 Logs — traces & observability

Every LLM call: tokens, latency, cost, and decision context.

<p align="center"><img src="docs/screenshots/v5/logs.png" width="92%" alt="🔭 Logs — traces & observability"/></p>

### 🐙 GitHub — repos & PRs

Connect repositories and manage the agent's delivery surface.

<p align="center"><img src="docs/screenshots/v5/github.png" width="92%" alt="🐙 GitHub — repos & PRs"/></p>

### 🏢 Company — operating context

An onboarded company's detected stack, systems, and SEO/health.

<p align="center"><img src="docs/screenshots/v5/company.png" width="92%" alt="🏢 Company — operating context"/></p>

### ✨ Onboarding — setup wizard

Scan a website and stand up its specialist agency in minutes.

<p align="center"><img src="docs/screenshots/v5/onboarding.png" width="92%" alt="✨ Onboarding — setup wizard"/></p>

### 🔁 Loops — autonomous fleet

Every autonomous loop catalogued: readiness score, maturity, self-heal coverage, drift status, and cost estimate.

<p align="center"><img src="docs/screenshots/v5/loops.png" width="92%" alt="🔁 Loops — autonomous fleet"/></p>

### 🩺 Doctor — diagnostics

System self-checks and autonomy readiness probes.

<p align="center"><img src="docs/screenshots/v5/doctor.png" width="92%" alt="🩺 Doctor — diagnostics"/></p>

### 🛡 Admin — users & access

Manage users, roles, instance activation, and onboarding gates.

<p align="center"><img src="docs/screenshots/v5/admin.png" width="92%" alt="🛡 Admin — users & access"/></p>

### 📱 Mobile

Responsive layout — sign in, view the dashboard, and work the task board from a phone.

<p align="center">
  <img src="docs/screenshots/v5/mobile-login.png" width="30%" alt="Mobile login"/>
  &nbsp;
  <img src="docs/screenshots/v5/mobile-dashboard.png" width="30%" alt="Mobile dashboard"/>
  &nbsp;
  <img src="docs/screenshots/v5/mobile-tasks.png" width="30%" alt="Mobile task board"/>
</p>
<!-- README_UI_GALLERY:END -->

### Durable runs and local-first controls

Workers panel and a multi-step run parked for a bound approval, captured from a local backend with a real worker process. The privacy mode card asks before allowing paid providers.

<p align="center"><img src="docs/screenshots/local-first/runs-workers.png" width="92%" alt="Runs screen with the Workers panel"/></p>
<p align="center"><img src="docs/screenshots/local-first/run-approval-steps.png" width="92%" alt="A run waiting for a bound approval, with its steps"/></p>
<p align="center"><img src="docs/screenshots/local-first/providers-paid-confirm.png" width="92%" alt="Privacy mode card confirming before paid providers"/></p>

</details>

---

## Architecture and security

A React SPA (Cloudflare Worker) over a FastAPI backend (hosted on Altare, or self-hosted with Docker), MongoDB or SQLite
storage, one LLM router for every model call (local first, within the privacy mode), a
durable run layer (run records, leases with fencing, operation ledger, bound approvals,
checkpoints, crash recovery) and a persisted workflow state machine with human-in-the-loop
gates. Design decisions: [durable execution](docs/adr/durable-execution-engine.md) ·
[local-first routing](docs/adr/local-first-provider-routing.md). Secrets are env-only, every endpoint is authenticated with
three-role RBAC, tasks run in per-task git worktrees, and CI runs Bandit, CodeQL, secret
scanning, dependency CVE audits and SBOM generation. Details:
[platform-guide.md](docs/platform-guide.md#architecture) ·
[threat model](docs/governance/threat-model.md).

MIT. See [LICENSE](LICENSE). If you copy files or patterns out of this repo,
keep the copyright and permission notice from `LICENSE` with them, as the MIT
licence requires. This is a one-maintainer codebase with large modules
(`backend/server.py` alone is over 11k lines): copy the patterns you need
rather than taking it on as a dependency.

## Need assistance?

The software is free and always will be (MIT). If you'd like a hand putting it to work, or advice on AI adoption in general, I'm happy to help.

> I built this platform end to end: multi-provider LLM routing with failover, multi-agent orchestration, human-approval workflows, observability, and a CI pipeline where the agents ship their own code ([proof](proof/agent-built.md)). I consult on AI strategy and agentic automation. I can deploy this platform on your infrastructure with top-tier models, onboard your company, and tune the specialist fleet to your stack. A hands-on 2-week pilot is the usual starting point. Early design partners get generous terms in exchange for a public case study.

- 📧 **strikersam@gmail.com**: send your URL and what you'd like automated first
- 📋 [**Request a pilot or ask a question**](https://github.com/strikersam/autonomous-ai-agency/issues/new?template=pilot-request.yml): a public form, answered within 48 hours
- Or [run the audit on your own site](#what-it-does) and send me the report. I'll walk you through what the fleet would do about it, free.

## Contributing

Issues and PRs are welcome. [**CONTRIBUTING.md**](CONTRIBUTING.md) covers dev setup, coding standards and the PR checklist. [**SECURITY.md**](SECURITY.md) covers vulnerability disclosure. [A large share of merged PRs here are agent-authored](proof/agent-built.md), so reading a few recent ones is the fastest way to see the quality bar.

If you'd rather point an agent at a gap than fix it yourself, [open an issue](https://github.com/strikersam/autonomous-ai-agency/issues/new). The fleet's inbound-issue triage may pick it up.

---

<div align="center">

<img src="docs/assets/sam-logo.svg" alt="SAM" width="56" />

**Autonomous AI Agency**: the AI team that works while you sleep, on a server you own.

<sub>For engineers and operators who want the leverage of frontier AI without the cloud bill, the privacy compromise or the headcount.</sub>

<br/><br/>

[![Star History Chart](https://api.star-history.com/svg?repos=strikersam/autonomous-ai-agency&type=Date)](https://star-history.com/#strikersam/autonomous-ai-agency&Date)

If this is useful to you, a star helps other people with the same problem find it.

</div>
