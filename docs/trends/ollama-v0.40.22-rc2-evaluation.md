# Ollama v0.40.22-rc2 evaluation

**Date:** 2026-02-11 (evaluation only — no version, Dockerfile, compose or config change was made in this step)

**Versions compared:**

| Side | Version | Where it is referenced |
| --- | --- | --- |
| Current (in use by local-llm-server) | `ollama/ollama:latest` (floating tag, no exact version pinned anywhere in the repo) | `docker-compose.yml`, `docker-compose.prod.yml`, `docker/local-ai-stack/docker-compose.yml` |
| Candidate | `ollama/ollama:0.40.22-rc2` (upstream **pre-release** tag) | not referenced anywhere in the repo yet |

> Note on the "current" side: searches for a hard-coded Ollama version string (`ollama/ollama:<ver>`, `OLLAMA_VERSION`) across `Dockerfile`, `docker-compose*.yml` and `config/` returned **no matches**. The only pin in the repo is the moving `latest` tag, so there is no committed baseline version to diff against. That is itself the most important finding below.

## Upstream changes

What could be verified from the candidate tag itself:

- **v0.40.22-rc2 is a release candidate**, not a stable release. Upstream ships `-rc*` tags as pre-release previews of the next stable line; they are explicitly *not* intended as production pins.
- **The API documentation has been relocated.** In the candidate tree, `docs/api.md` is now a stub whose content is: "Note: Ollama's API docs are moving to https://docs.ollama.com/api", with only an index of endpoints left behind. The endpoint surface (`/api/generate`, `/api/chat`, `/api/embed`, `/api/tags`, `/api/show`, `/api/copy`, `/api/pull`, `/api/push`, `/api/ps`, `/api/version`) is unchanged in that stub, so the proxy's contract looks intact at this level, but any docs scraping / doc-relative references in this repo now point at a stub.
- **The GitHub release-notes page for the tag could not be retrieved** (`https://api.github.com/repos/ollama/ollama/releases/tags/v0.40.22-rc2` → HTTP 404, i.e. the tag is not exposed as a GitHub *Release*, consistent with it being a pre-release). Therefore **no authoritative upstream changelog was obtainable**: no upstream statement about new features, bug fixes, breaking API/schema changes, embedding or model-format changes, auth/CORS/rate-limit behaviour, or GPU/VRAM requirement changes.

Impact of that last point: the changes are currently **unknown by evidence**, only inferable from the fact that an rc sits between two stable 0.40.x builds (so: incremental runtime/model-runner fixes, no planned schema break expected — but that is an assumption, not a fact).

## Impact on local-llm-server

**What breaks:** nothing is known to break. Because the compose files use `ollama/ollama:latest`, the repo does not currently protect itself from *any* upstream change — an rc pulled in by `latest` today would be just as unreviewed as a deliberate rc bump. Nothing in the proxy (`proxy/`, `agent/`) is version-gated, so there is no code path that would fail on a version string; the risk surface is runtime behaviour (model runner, quantisation support, context/`num_ctx` defaults, embedding dimensionality for stored vectors) rather than compile-time.

**What is gained:** unknown-but-plausibly incremental — rc builds in the 0.40.x line normally carry llama.cpp runner upgrades (new model architectures, better GPU offload) and bug fixes. Without the upstream notes this cannot be quantified, so the *verified* gain is **zero**.

**Effort estimate for an upgrade (if it were done):**

| Work item | Estimate |
| --- | --- |
| Replace floating `latest` with an explicit, digest- or tag-pinned version in all three compose files (+ `.env.example` documented knob) | ~0.5 h, low risk |
| Re-read the candidate diff (`docs/`, `server/`, `cmd/`) once real release notes exist, for breaking API/embedding changes | ~1–2 h |
| Re-run/extend the contract tests against the new runtime (`tests/test_review_autopilot.py`, `tests/test_trend_watcher.py` + a smoke test of `/v1/chat/completions` and `/v1/embeddings`) | ~1–2 h |
| Re-pull/re-verify models and check embedding dimensionality did not change (would invalidate the Mongo vector store) | ~1 h, highest risk item |
| **Total** | **~0.5–1 day**, dominated by verification, not by the edit |

## Recommendation

**Defer — do not upgrade to v0.40.22-rc2 now.** Do not open a version-bump change.

Reasoning:

1. It is a **pre-release**. Nothing in this repo's policy or evidence supports putting an rc behind a runtime that serves an authenticated public OpenAI-compatible proxy.
2. The **upstream changelog is not retrievable** (tag is not a GitHub Release), so the upgrade would be an unreviewed change with no documented risk surface.
3. The **verified benefit is zero** while the *actual* defect — the repo pins `latest`, i.e. has no reproducible runtime at all — stays unfixed. Bumping to an rc would make reproducibility worse, not better.
4. The one concrete upstream change that was observable (API docs moving to docs.ollama.com) is documentation-only and does not justify a runtime change on its own.

**Follow-up work an upgrade would require, in order:**

1. Wait for the stable `v0.40.22` (or the next stable 0.40.x) tag and read its release notes; if no notes exist, diff `server/` + `docs/api.md` against the previous stable tag by hand.
2. Introduce a single explicit pin (e.g. `OLLAMA_IMAGE=ollama/ollama:0.40.22` resolved through `.env`) and reference it from `docker-compose.yml`, `docker-compose.prod.yml` and `docker/local-ai-stack/docker-compose.yml` instead of `latest`. This should land **before** any version-specific upgrade so the current runtime is at least reproducible.
3. Smoke-test `/v1/chat/completions` and `/v1/embeddings` through the proxy; confirm embedding dimensionality is unchanged (otherwise a Mongo re-index migration is required).
4. Only then consider an rc, and only in `docker/local-ai-stack` as a canary — never as the prod pin.