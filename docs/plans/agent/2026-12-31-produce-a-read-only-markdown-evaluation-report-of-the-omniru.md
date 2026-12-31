# Plan: Produce a read-only Markdown evaluation report of the OmniRUA paper against this autonomous AI agency platform, ending with NOT USEFUL or USEFUL, with direct evidence from the paper and codebase.

Written by the agent on 2026-12-31; the PR is reviewed against it.

## Files that change
- `ARCHITECTURE.md`
- `OMNIRUA_EVALUATION.md`
- `agent/checkpoint.py`
- `agent/loop.py`
- `agent/memory.py`
- `agent/voice.py`
- `backend/server.py`
- `config/llm/routing.yaml`

## Order of work
1. Fetch the OmniRUA paper from arXiv (abs and PDF URLs) and via Semantic Scholar / web search as fallbacks to obtain the paper's actual content. Done when: Paper content obtained (title, abstract, contributions, claims) or all sources confirmed inaccessible.
2. Inspect the codebase to confirm the platform's nature: FastAPI backend, agent/ package, LLM provider abstraction, external STT/TTS voice pipeline, memory/checkpoint/resume modules, and absence of model-weight/KV-cache/adapter code. Done when: Direct codebase evidence gathered for comparison against OmniRUA's contributions.
3. Write a read-only Markdown evaluation report comparing OmniRUA's four contributions against the platform, ending with NOT USEFUL or USEFUL, citing paper and code evidence. Done when: Report file exists, evaluates each contribution, ends with exactly one line NOT USEFUL: ... or USEFUL: ...

## Risks
- The OmniRUA paper (arXiv:2612.45239v1) has repeatedly failed to load from all sources; if it remains inaccessible, the report must state that and evaluate only from the task brief's quoted abstract, clearly marked as unverified.
