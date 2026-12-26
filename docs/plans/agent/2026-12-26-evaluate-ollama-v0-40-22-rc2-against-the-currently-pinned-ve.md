# Plan: Evaluate Ollama v0.40.22-rc2 against the currently pinned version and record a written recommendation in docs/trends/ollama-v0.40.22-rc2-evaluation.md without performing the upgrade.

Written by the agent on 2026-12-26; the PR is reviewed against it.

## Files that change
- `docs/trends/ollama-v0.40.22-rc2-evaluation.md`

## Order of work
1. Establish ground truth on both sides of the comparison. Fetch the upstream release notes for v0.40.22-rc2 (https://github.com/ollama/ollama/releases/tag/v0.40.22-rc2, falling back to the local docs/ mirror if the fetch fails) and locate every place the project pins or configures an Ollama version: search for 'ollama' plus version strings in Dockerfile, docker-compose.yml, config/, and the architecture map in AGENTS.md. Record: current pinned version, whether v0.40.22-rc2 is a release candidate (pre-release) tag, and any new features / bug fixes / breaking changes (API schema, embedding or model-format changes, auth/CORS/rate-limit behaviour, resource or GPU requirements) that touch the OpenAI-compatible proxy in this repo. Done when: The current pinned Ollama version is stated with the file and line it came from, and the v0.40.22-rc2 changes are summarised by category (feature / fix / breaking), with breaking changes called out explicitly or explicitly recorded as none.
2. Write the brief evaluation to docs/trends/ollama-v0.40.22-rc2-evaluation.md: header with date and the two versions compared, an 'Upstream changes' section, an 'Impact on local-llm-server' section (what breaks, what is gained, effort estimate), and a clear 'Recommendation' (upgrade now / defer / reject) with the reasoning and the concrete follow-up work an upgrade would require. Do NOT change any pinned version, Dockerfile, compose file, or config value, and do not open a version-bump change. Done when: docs/trends/ollama-v0.40.22-rc2-evaluation.md exists, names both the current and candidate Ollama versions, lists upstream changes with impact, and ends with an unambiguous upgrade recommendation; git diff shows no modification to Dockerfile, docker-compose.yml, or any file under config/.

## Risks
- The tag v0.40.22-rc2 is a release candidate; promoting it could pull pre-release behaviour into a self-hosted proxy, so the recommendation must weigh that explicitly.
- The GitHub release page may be unreachable or the tag may not exist upstream; the local docs/ mirror may be stale, and the evaluation must say which source was used.
- The current version may not be pinned anywhere findable, making the 'compare with current version' half unverifiable — record that gap rather than guessing.
- Changelog parity check may flag the new doc if the change is classified as behaviour-changing; the commit prefix docs: is exempt per CLAUDE.md rule 34, so use it and add no changelog entry unless the parity script complains.
