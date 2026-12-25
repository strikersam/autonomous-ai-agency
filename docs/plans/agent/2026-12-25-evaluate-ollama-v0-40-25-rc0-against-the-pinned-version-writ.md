# Plan: Evaluate Ollama v0.40.25-rc0 against the pinned version, write a short evaluation doc, and add one identical changelog entry to both CHANGELOG.md and docs/changelog.md.

Written by the agent on 2026-12-25; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `Dockerfile`
- `docker-compose.yml`
- `docs/changelog.md`
- `docs/ollama-v0.40.25-rc0-eval.md`
- `pyproject.toml`
- `requirements.txt`

## Order of work
1. Read current Ollama version pinned in docker-compose.yml, Dockerfile*, requirements.txt, pyproject.toml. Done when: Current pinned Ollama version identified from project files.
2. Fetch Ollama v0.40.25-rc0 release notes from GitHub API and identify breaking changes/features relevant to model loading, API, GPU support. Done when: Release notes content captured; key changes listed.
3. Write a 50-line max summary to docs/ollama-v0.40.25-rc0-eval.md with current version, new version, key changes, risk assessment, recommendation (upgrade/wait/skip). Done when: Evaluation doc exists, <= 50 lines, contains all required sections.
4. Add one identical changelog entry 'Added Ollama v0.40.25-rc0 evaluation doc' under ## [Unreleased] in both CHANGELOG.md and docs/changelog.md, byte-identical. Done when: Both changelogs contain exactly one new identical entry under ## [Unreleased]; python scripts/check_changelog_parity.py passes.

## Risks
- Duplicate changelog entries from prior failed attempts may already exist; must dedupe before adding the single entry.
- SEARCH must match exactly one place; copy file content exactly as shown including indentation.
