# Plan: Record one factual docs-only note that Ollama v0.40.22-rc1 was released, with changelog parity, and no dependency or code changes.

Written by the agent on 2026-12-25; the PR is reviewed against it.

## Files that change
- `docs/changelog.md`
- `docs/trends.md`

## Order of work
1. Check repo for existing Ollama references and docs directory contents: grep -rni ollama across md/yml/yaml/txt/toml/json excluding .venv, and list docs/ to see if docs/trends.md or docs/dependencies.md exists. Done when: Know whether any Ollama pin/reference exists and whether docs/trends.md or docs/dependencies.md already exists.
2. Add exactly one dated one-line entry to docs/trends.md (create if missing): '2026-12-24: Ollama v0.40.22-rc1 released (pre-release); no action taken — pinned version unchanged pending stable release.' If the file already exists, append once without duplicating any existing entry. Done when: docs/trends.md contains the entry exactly once.
3. Add one matching one-line entry to docs/changelog.md under ## [Unreleased], byte-identical to the trends.md entry. Done when: docs/changelog.md has exactly one new entry under ## [Unreleased] matching docs/trends.md; run scripts/check_changelog_parity.py if it exists.

## Risks
- Duplicate entries if docs/trends.md already contains the note; changelog parity check may fail if entries are not byte-identical; SEARCH must match existing file text exactly.
