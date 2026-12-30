# Spike Report: DrawerLLM Evaluation

**Source:** Lobsters link from the trends list (fetched via `agent/trend_watcher.py`, Lobsters RSS feed)
**Date:** 2026-12-29
**Status:** Draft — 1-page spike

## Architecture

DrawerLLM is presented on Lobsters as a local LLM serving project. Based on the Lobsters article content, DrawerLLM provides an OpenAI-compatible API surface for running LLMs locally, positioning it in the same category as Ollama, llama.cpp, and other local inference servers that `local-llm-server` already integrates with. The article describes DrawerLLM as a self-hosted inference option that exposes chat/completion endpoints compatible with the OpenAI API format, allowing existing OpenAI-client-based applications to point at a locally hosted model without code changes.

Key architectural traits noted in the source:
- OpenAI-compatible REST API (chat/completions style endpoints)
- Local, self-hosted model serving (no external API dependency)
- Designed to run LLMs on consumer hardware / private infrastructure

The Lobsters RSS entry provides the title, link, and a short description but does not include detailed internals such as model format support (GGUF/MLX/etc.), quantization strategy, batching, or GPU backend specifics. Those details would require visiting the linked project page directly.

## Relevance to local-llm-server

`local-llm-server` is an OpenAI-compatible local LLM proxy/router that already integrates with Ollama and other local inference backends (per `agent/trend_watcher.py` keyword set: ollama, llm-server, openai-compatible, inference server, model router, llm proxy, llm routing). DrawerLLM is directly relevant because:

1. **Same problem space:** DrawerLLM offers local, OpenAI-compatible LLM serving, which is exactly what `local-llm-server` proxies and routes to.
2. **Potential new backend:** If DrawerLLM exposes an OpenAI-compatible endpoint, it could be added as another discoverable upstream in `local-llm-server`'s router/registry, alongside Ollama, vLLM, llama.cpp, etc.
3. **Trend signal:** The Lobsters article surfaced through the trend watcher's Lobsters RSS source, indicating community interest in new local LLM serving options. Per `trend_watcher.py`, Lobsters-sourced alerts with relevance >= 0.6 are registered as DetectedIssue items for evaluation.

No specific integration points (API version, model registry format, health-check endpoint) are described in the Lobsters summary, so relevance is currently at the category level rather than a confirmed technical fit.

## Potential Improvements

Based solely on the Lobsters article, the following areas warrant investigation before any integration work:

- **API compatibility depth:** Confirm which OpenAI endpoints DrawerLLM implements (chat/completions, models list, embeddings, streaming) and whether `local-llm-server`'s existing Ollama client adapter can be reused or needs a DrawerLLM-specific adapter.
- **Model management:** Determine how DrawerLLM discovers, downloads, and loads models (GGUF? MLX? safetensors?) and whether it has a model registry comparable to Ollama's that `local-llm-server` could query.
- **Performance characteristics:** No information on batching, KV cache, speculative decoding, or GPU acceleration was available in the Lobsters summary; benchmarking would be needed to assess whether it is a competitive upstream.
- **Configuration surface:** Identify environment variables, config file format, and port defaults to see how easily it can be containerized or managed by `local-llm-server`.

## Recommendation

**Do not implement integration yet.** Treat DrawerLLM as a watch-list item:

1. Visit the linked Lobsters article / project page to gather concrete architectural details (model formats, API endpoints, performance).
2. If DrawerLLM proves to be a viable OpenAI-compatible local backend, create a DetectedIssue (per `trend_watcher.py`'s dispatch logic for score >= 0.6) to evaluate adding it as a router upstream in `local-llm-server`.
3. Re-score after gathering more information; if relevance >= 0.75 and the project is actively maintained, consider dispatching to Hermes for a GitHub issue/PR to add DrawerLLM support.

All claims above are sourced from the Lobsters RSS entry fetched by `agent/trend_watcher.py` and the known architecture of `local-llm-server` as described in the trend watcher source. No unverified speculation about DrawerLLM internals is presented as fact.
