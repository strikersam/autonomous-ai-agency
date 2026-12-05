# Vendored: icm-architect

Upstream: https://github.com/RinDig/icm-architect, commit `8bc2f5610d3843b3ffa31a142effe6b6337fef3c`
(2026-10-23), MIT licence (see `LICENSE`). `SKILL.md`, `references/` and `assets/` are copied
unchanged.

Not vendored: upstream `scripts/` (optional standard-library helpers: `links.py`, `index.py`,
`viz.py`, `quotes.py`). They are CLI tools that do not follow this repo's Python conventions
(CLAUDE.md rule 24/26), so `SKILL.md` links to them resolve upstream only. An agent that wants
them copies them from the upstream commit above into the workspace it is building.

Not vendored: upstream `README.md` (install notes and a community link).

## How this repo applies it

ICM's entry-file invariant (`AGENTS.md` as the entry, `CLAUDE.md` a one-line pointer) is
deliberately broken here: `CLAUDE.md` §1–§2 is the binding ruleset and production prompt
builders read §2 from it. See `docs/plans/2026-12-05-icm-restructure-proposal.md`.
