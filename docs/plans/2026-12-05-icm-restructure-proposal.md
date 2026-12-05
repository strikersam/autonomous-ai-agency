# ICM restructure proposal — repo folder layout

Status: **partly executed 2026-12-05** (operator: "do the recommended"). See §7 for what
shipped and what is held, and why.

Source method: [RinDig/icm-architect](https://github.com/RinDig/icm-architect) (Interpretable
Context Methodology, arXiv:2603.16021), *Restructure mode*: inventory → classify → find
referrers → **propose and get approval** → copy/verify/remove → walk test.

## 1. Inventory (2026-12-05, commit `c186e10`)

- 115 entries at the repo root, of which **29 are Python modules**, 11 `Dockerfile.*`,
  4 `docker-compose*.yml`, 3 stray web files (`index.html`, `script.js`,
  `github-pages-*.html`) and ~15 markdown files.
- Largest tracked trees: `tests/` 789, `docs/` 293, `packages/` 168, `harness/` 125,
  `frontend/` 123, `scripts/` 118, `agent/` 108, `services/` 87, `agents/` 56.
- Many single-purpose top-level packages of 1–7 files: `features/`, `workflow/`,
  `workspace/`, `sync/`, `setup/`, `schedules/`, `hardware/`, `db/`, `models/`,
  `providers/`, `worker/`, `memory/`.

## 2. Referrer check (ICM step 4) — why a big-bang move is unsafe

Every root module has live referrers (imports + path strings, excluding changelogs):

| Module | importers | path refs | Note |
|---|---|---|---|
| `proxy.py` | 31 | 108 | `uvicorn proxy:app`, Dockerfiles, `render.yaml`, tests' `monkeypatch` strings |
| `key_store.py` | 7 | 52 | **risky module** (CLAUDE.md rule 15) |
| `telegram_bot.py` | 19 | 33 | |
| `audit.py` | 10 | 37 | |
| `langfuse_obs.py` | 16 | 18 | |
| `direct_chat.py`, `chat_handlers.py` | 10 / 6 | 19 / 23 | |

Counts are from `git grep` on `from|import <mod>` and `<mod>.py`; dotted `monkeypatch`
targets (`"proxy.X"`) are **not** counted, so real exposure is higher. Outside consumers the
tree cannot show: Render start commands, deploy hooks, the operator's local scripts.

Low-risk candidates also have referrers: `proof/` (a workflow + `loops/registry.yaml`),
`brag-output/` (README), `_scripts/` (4 files incl. tests), `index.html` (2 workflows,
2 Dockerfiles, `agent/pr_gate.py`).

## 3. Conflicts between ICM and this repo's binding rules

| ICM invariant | This repo | Recommendation |
|---|---|---|
| `AGENTS.md` is the entry; `CLAUDE.md` is a one-line pointer | `CLAUDE.md` holds §1–§2 rules; `agents/profiles.py` and `.github/scripts/generate_context.py` extract §2 from it; `scripts/check_verification_rule.py` checks parity | **Keep as is.** Inverting breaks two production prompt paths. Record the deliberate break in `AGENTS.md` (ICM allows this). |
| Entry file < ~60 lines, routing only | `CLAUDE.md` 299 lines, `AGENTS.md` 322 lines | Trim `AGENTS.md` toward routing; move reference payload into `docs/reference/`. |
| One `CONTEXT.md` contract per working folder | `agent/CLAUDE.md`, `router/CLAUDE.md` exist; most packages have none | Add short `CONTEXT.md` only where agents actually edit (agent, router, packages/ai, services). |
| Factory vs product apart | `brag-output/` (8.9 MB media), `proof/audits/`, `graphify-out/` sit at root | Move products under one `artifacts/` shelf. |
| Status on disk, generated indexes | `.claude/state/` already does this | No change. |

## 4. Proposed phases (each one PR, each ending in a check)

**Phase 1 — root clutter, no Python imports touched** (low risk)
- `brag-output/` → `artifacts/brag/`; `proof/` → `artifacts/proof/` (update workflow,
  `loops/registry.yaml`, 2 scripts, README).
- `_scripts/` → `scripts/oneoff/` (update 4 referrers).
- `memory/PRD.md` → `docs/product/PRD.md` (0 referrers).
- Check: `pytest -x`, `loop_registry.py audit --check`, `compileall`, grep for old paths = 0.

**Phase 2 — container files** (medium)
- `Dockerfile.*` → `docker/` and `docker-compose.*.yml` → `deploy/compose/`; keep root
  `Dockerfile` and `docker-compose.yml`. Update `render.yaml`, workflows, Makefile.
- Check: `docker build` of each moved file in CI; Render blueprint paths re-verified.

**Phase 3 — root Python modules into a package** (high; needs rule 40 approval)
- Group by role, e.g. `packages/telegram/` (bot, service, inbound handlers),
  `packages/observability/` (langfuse_obs, audit, log_watcher, trend_analysis),
  `packages/billing/` (cost_insights, infra_cost, commercial_equivalent, tokens).
- Leave a re-export shim at each old path for one release so `import x` and
  `monkeypatch("x.Y")` keep working; delete shims in a follow-up.
- **Not moved:** `proxy.py`, `app_settings.py`, `key_store.py`, `secrets_store.py`
  (entrypoint / risky modules — separate, reviewed change).
- Check: full `pytest -x`, frontend build, a manual Render deploy smoke test.

**Phase 4 — ICM catalog layer** (docs only)
- `AGENTS.md` trimmed to a routing table; payload to `docs/reference/`.
- `CONTEXT.md` contracts for `agent/`, `router/`, `packages/ai/`, `services/`.
- Optional `map/` System map per icm-architect `references/system-map.md`, seeded from the
  existing graphify graph rather than a second tool.

## 5. Explicitly out of scope

- Renaming `CLAUDE.md` / making it a pointer (see §3).
- Folding small top-level packages (`features/`, `workflow/`, `sync/`, …) into `packages/`
  until phase 3 proves the shim approach.
- Deleting anything. Dead candidates go to `_archive/` only after a referrer check.

## 6. Decision needed

Approve phases (1 / 1–2 / 1–4) and whether phase 3 may proceed under rule 40.

## 7. Outcome (2026-12-05)

Shipped:
- `brag-output/` → `artifacts/brag/` (README image path updated).
- `_scripts/*.py` → `scripts/oneoff/` (leading underscores dropped; dead test exclusion removed).
- `memory/PRD.md` → `docs/product/PRD.md`.
- `harness/skills/icm-architect/` vendored from upstream (docs and templates only; see its
  `VENDORED.md`), linked from `.claude/skills/`, listed in the skills index.
- Routing rows in `AGENTS.md` → Further reading.

Held, with the referrer finding that stopped each:
- `proof/` stays at the root: the public site (`frontend/public/home.html`) links to its
  GitHub URLs, and outside links cannot be updated from this tree.
- Phase 2 (Dockerfiles): `render.yaml` builds production (`local-llm-server`, worker, telegram,
  hermes, render-mcp) from root `Dockerfile.*` paths. Whether Render re-reads the blueprint on
  the next manual deploy could not be checked (Render MCP unreachable this session); a wrong
  guess breaks the production build. Moving only the non-Render ones would split Dockerfiles
  across two places, which is worse than now.
- Phase 3 (root modules): with the shim approach the root keeps a file per moved module for a
  release, so the root gets *more* crowded before it gets less; removing the shims touches
  100+ references including `proxy.py` (rule 40). Needs its own reviewed PR.
- Phase 4 `CONTEXT.md` per folder: `agent/CLAUDE.md` and `router/CLAUDE.md` already are those
  contracts; a second file would store the same facts twice (ICM invariant 8). `AGENTS.md`
  trim deferred: it carries the rule-49 mirror and the file-size exception list other rules
  point at.
