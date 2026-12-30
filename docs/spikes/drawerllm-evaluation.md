# Spike Report: DrawerLLM Evaluation

**Status:** Draft  
**Date:** 2026-01-15  
**Author:** Spike (automated trend digest follow-up)  
**Source:** Lobsters link from Weekly AI Trend Digest (could not be fetched — see Limitations)

---

## 1. Architecture

The Lobsters page about DrawerLLM could not be retrieved because lobste.rs is protected by an Anubis proof-of-work challenge that blocks automated fetchers. No primary source content was read. The Weekly AI Trend Digest entry that surfaced the link did not include an architecture summary, model list, backend details, license, or line-count information.

Consequently, this report contains **no verified architectural claims** about DrawerLLM. Any details about model formats (GGUF, Safetensors, ONNX), hardware backends (CPU, CUDA, Metal, Vulcan), wrapping of llama.cpp / MLX / ONNX Runtime, server stack (FastAPI/uvicorn), configuration format (YAML profiles), license, maintainer count, or codebase size are **unverified speculation** and are intentionally omitted from this document.

What is known from the trend digest only:
- A Lobsters submission mentioning "DrawerLLM" exists.
- It was flagged as relevant to local LLM serving / inference trends.

---

## 2. Relevance to local-llm-server

`local-llm-server` (referenced in docs/adr/009-local-llm-proxy.md and packages/ai/local_inference.py) is the repository's local LLM inference and proxy layer. It currently handles model discovery, provider routing, and local inference orchestration.

Because DrawerLLM's architecture is unknown, a concrete relevance assessment is not possible. At a high level, if DrawerLLM is a local LLM serving tool, it could be relevant in one of three ways:

| Potential relevance | Basis | Verification needed |
|---------------------|-------|---------------------|
| Alternative local inference engine | If DrawerLLM serves models locally | Read Lobsters page / repo README |
| Complementary proxy/router | If DrawerLLM routes between local backends | Compare with packages/ai/router.py |
| Not relevant | If DrawerLLM is cloud-only or unrelated to serving | Confirm deployment model |

No comparison table or scoring is included because the underlying facts are unavailable.

---

## 3. Potential Improvements

No specific improvements to `local-llm-server` can be derived from DrawerLLM without access to its source or documentation. Generic areas where a local LLM server project commonly evaluates external tools:

- Model discovery and auto-download workflows
- Quantization format support (GGUF, EXL2, AWQ, etc.)
- Hardware backend abstraction (CPU, CUDA, Metal, Vulkan, TPU)
- OpenAI-compatible API surface and streaming
- Configuration schema (YAML profiles, environment overrides)
- Observability, health checks, and metrics

These are listed as **generic categories only**, not as DrawerLLM-specific findings.

---

## 4. Recommendation

**Monitor, do not adopt.**

- Do not integrate or reference DrawerLLM in `local-llm-server` until its architecture, license, and maintenance status are verified.
- Assign a team member to manually read the Lobsters submission and, if linked, the DrawerLLM repository README.
- If DrawerLLM proves to be a local LLM serving tool with a compatible license, re-evaluate for potential adoption or ideas.
- If the Lobsters page remains inaccessible, treat DrawerLLM as an unverified lead and close the spike without action.

---

## Limitations

- The Lobsters URL was blocked by Anubis proof-of-work; no page content was read.
- The Weekly AI Trend Digest entry provided no architectural details.
- All DrawerLLM-specific claims in this report are marked as unknown; nothing is presented as verified fact.
- This is a 1-page spike report intended to document the attempt and the decision to defer, not a deep technical evaluation.
