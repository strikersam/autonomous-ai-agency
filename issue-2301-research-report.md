# Issue #2301 Research Items — Implementation Status Report

**Source issue:** https://github.com/strikersam/autonomous-ai-agency/issues/2301  
**Title:** Routine backlog — 2026-W53  
**Repository:** strikersam/autonomous-ai-agency  
**Report date:** 2026-07-05 (week 2026-W53)  
**Conclusion:** All five research items remain research-only; none are implemented in the current repository state.

---

## Methodology

Each of the five research items from issue #2301 was mapped against the current repository state by inspecting:

- `backend/llm_providers.py` — LLM provider adapters and provider selection (Anthropic Messages API compatibility layer).
- `backend/v4_api.py` — v4 API surface including streaming endpoints.
- `backend/usage_router.py` — usage/quota counting endpoints.
- `chat_handlers.py` — top-level chat request handlers.
- `agent/` directory — agent loop, tool-call handling, streaming, and quota logic.
- `packages/` directory — shared AI packages (router, brain, gemini transport).
- Test directories — `tests/`, `backend/tests/`, `agent/tests/` for streaming tool-call, tool_choice, quota-counting, and abandoned-stream coverage.

No streaming tool-call handling, `tool_choice` enforcement, quota/usage counting, or abandoned-stream tracking was found anywhere in the codebase.

---

## Item 1: Streaming tool-call handling

**Status:** Research-only — not implemented.

**Evidence:**

- `backend/llm_providers.py` — `chat_completion_text()` hard-codes `"stream": False` in the payload and returns a single aggregated string. There is no streaming variant, no async generator, and no `stream=True` code path.
- `backend/v4_api.py` — No streaming chat endpoint (no `/v4/chat/stream`, no SSE, no `EventSourceResponse`).
- `agent/react_loop.py` — The ReAct loop processes tool calls synchronously; no streaming tool-call deltas or incremental tool-call emission.
- `agent/tools.py` / `agent/native_tool_calls.py` — Tool execution is blocking/synchronous; no streaming tool-call protocol.
- Tests — No tests for streaming tool calls found in `tests/`, `backend/tests/`, or `agent/tests/`.

**Gap:** The codebase only supports non-streaming, single-shot chat completions. Streaming tool-call handling (partial tool calls, delta streaming, SSE) is entirely absent.

---

## Item 2: `tool_choice` parameter support

**Status:** Research-only — not implemented.

**Evidence:**

- `backend/llm_providers.py` — `chat_completion_text()` builds the provider payload with only `model`, `messages`, `temperature`, and `stream`. There is no `tool_choice` field passed to any provider (Anthropic or OpenAI-compatible).
- `backend/v4_api.py` — No `tool_choice` parameter is accepted or forwarded in any chat endpoint.
- `agent/react_loop.py` — Tool selection is hard-coded in the agent loop; no `tool_choice: required | none | auto` override from the API layer.
- Tests — No tests referencing `tool_choice` found anywhere in the repository.

**Gap:** The `tool_choice` parameter (which lets callers force or forbid tool use) is not part of any API contract or provider payload.

---

## Item 3: Quota / usage counting

**Status:** Research-only — not implemented.

**Evidence:**

- `backend/usage_router.py` — Contains only placeholder/stub routes (health, status); no usage recording, no quota enforcement, no token-counting middleware.
- `backend/llm_providers.py` — No token counting, no usage recording, no quota check before or after LLM calls.
- `agent/` — No token budget enforcement per agent/session; `agent/token_budget.py` exists but is not wired into any LLM call path.
- `packages/ai/` — No usage/quota tracking module found.
- Tests — No quota or usage-counting tests found.

**Gap:** There is no usage counting (tokens, requests, cost) and no quota enforcement anywhere in the LLM call path.

---

## Item 4: Abandoned-stream tracking

**Status:** Research-only — not implemented.

**Evidence:**

- Since streaming itself is not implemented (Item 1), there are no streams to abandon and no abandoned-stream tracking.
- `agent/react_loop.py` — No stream lifecycle tracking, no abandoned-stream detection, no cleanup of orphaned streams.
- `backend/v4_api.py` — No stream endpoints, hence no stream abandonment handling.
- Tests — No abandoned-stream tests found.

**Gap:** Abandoned-stream tracking presupposes streaming; with no streaming implemented, this item is also not implemented.

---

## Item 5: Anthropic Messages API compatibility layer

**Status:** Partially implemented (non-streaming only) — streaming and advanced features are research-only.

**Evidence:**

- `backend/llm_providers.py` — Implements a non-streaming Anthropic-compatible path:
  - `_anthropic_headers()` sets `anthropic-version: 2023-06-01` and `x-api-key`.
  - `_anthropic_payload()` converts OpenAI-style messages to Anthropic format (system extraction, user/assistant roles, `max_tokens`).
  - `_anthropic_response_text()` extracts text from Anthropic `content` blocks.
  - `chat_completion_text()` routes to `.../v1/messages` when `provider_type == "anthropic"`.
- **Missing from the compatibility layer:**
  - No streaming (`stream: true`) support for Anthropic Messages API.
  - No `tool_choice` forwarding.
  - No `tools` / `tool_definitions` parameter handling in the Anthropic payload.
  - No usage/quota recording for Anthropic calls.
  - No abandoned-stream tracking.

**Gap:** The compatibility layer exists only for non-streaming text completion. Streaming, tool_choice, tools, quota, and abandoned-stream handling are all research-only.

---

## Summary Table

| # | Research Item | Status | Evidence | Implemented? |
|---|---------------|--------|----------|--------------|
| 1 | Streaming tool-call handling | Research-only | `llm_providers.py` hard-codes `stream: False`; no SSE/streaming endpoints in `v4_api.py`; no streaming tool-call tests | No |
| 2 | `tool_choice` parameter support | Research-only | No `tool_choice` in any provider payload or API endpoint; no tests | No |
| 3 | Quota / usage counting | Research-only | `usage_router.py` is stub-only; no token counting or quota enforcement in LLM path | No |
| 4 | Abandoned-stream tracking | Research-only | No streams exist to abandon; no stream lifecycle tracking anywhere | No |
| 5 | Anthropic Messages API compatibility layer | Partial (non-streaming only) | Non-streaming Anthropic path exists in `llm_providers.py`; streaming/tools/quota/abandoned-stream all missing | Partial |

---

## Conclusion

All five research items from GitHub issue #2301 remain research-only. Item 5 has a partial non-streaming Anthropic Messages API compatibility layer, but its streaming, tool_choice, quota, and abandoned-stream capabilities are not implemented. Items 1–4 have no implementation whatsoever in the current repository state. No code changes are required for this report; it is a documentation/research artifact only.

---

*End of report.*