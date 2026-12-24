# Plan: Produce a deployment-centric analysis of a hybrid linear/sparse-attention MoE (Qwen4-35B-A3B) on one H100 as a documented evaluation note, and record it in the repo's existing docs and changelog only 

Written by the agent on 2026-12-24; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`

## Order of work
1. Analyze where 'Evaluate:' portfolio initiatives and model/benchmark analyses are recorded in this repo. Read AGENTS.md and CLAUDE.md §1 (rules 30-38, 42, 49) first, then locate (a) any existing evaluation/benchmark/throughput-modelling code in the existing package (search for terms like benchmark, tokens_per_second, vram, kv cache, throughput, decode latency, quantisation), (b) the docs/ directory layout and how prior portfolio-initiative evaluations were written up, and (c) the current '## [Unreleased]' sections of CHANGELOG.md and docs/changelog.md. This task ships no new runtime behaviour: the paper it names is not implemented here, so the deliverable is a written evaluation placed in an existing docs home (e.g. the same docs subtree used for prior research evaluations) plus changelog entries. Confirm whether the capability described (hybrid linear/sparse attention MoE serving profile) is already modelled anywhere; if it is, change no files at all and report the paths. Done when: A list of real relative paths is produced: the docs file that will carry the analysis, the changelog files, and any existing code that already evaluates model deployment profiles; plus an explicit verdict of 'repo already covers this' vs 'one new docs note needed'.
2. Write the analysis into the single existing docs home identified in step 1 (no new package, no new top-level module): a short deployment-centric evaluation note for a hybrid linear/sparse-attention MoE of ~35B total / ~3B active on one H100 - covering memory footprint (weights + KV cache vs active-expert routing), why active-parameter count does not reduce KV or expert-weight residency, single-H100 serving ceilings (batch/concurrency vs context length), and what this repo's existing benchmarking/profiling code would need to measure it. State the follow-ups deliberately left out and cite the real file paths of the code that would own them. Then add one byte-identical entry under '## [Unreleased]' in CHANGELOG.md and docs/changelog.md, and run scripts/check_changelog_parity.py. Done when: python scripts/check_changelog_parity.py exits 0; the new docs note exists and names only real file paths; no new top-level module was added.

## Risks
- The task description is empty, so the initiative may have no code slice at all; risk of inventing a module the project does not need. Mitigated by step 1's 'repo already covers this' verdict.
- Adding a new docs subtree instead of reusing the existing evaluation docs home would violate the 'extend the existing package' rule.
- Changelog entries must be byte-identical below the header comment; the commit type prefix must not be one of the exempt ones or the hook will not expect the entry.
