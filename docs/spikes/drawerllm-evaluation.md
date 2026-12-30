# DrawerLLM Evaluation — Spike Report

**Status:** Draft, largely UNVERIFIED. The Lobsters link about DrawerLLM (referenced from the trends list) could not be fetched during this spike — the fetch attempts failed, so no DrawerLLM-specific claim below has been confirmed against the source. Everything marked **[UNVERIFIED]** is speculation based only on the project name and general LLM-serving context. Do not treat any **[UNVERIFIED]** line as fact.

## Architecture

No architecture details could be verified from the source page. What is known:

- A project named "DrawerLLM" was mentioned in the trends list with a Lobsters link. That is the only verified fact in this report.
- The Lobsters URL itself was not captured/confirmed in this spike, and the page content was not retrieved.

Open questions that must be answered from the source before any decision:

- **[UNVERIFIED]** Is DrawerLLM a model architecture, an inference/serving engine, a quantization scheme, a KV-cache/memory-management technique, or a training method? The name alone does not disambiguate this.
- **[UNVERIFIED]** What are its claimed memory, latency, and throughput characteristics, and on what hardware were they measured?
- **[UNVERIFIED]** What are its dependencies, license, and maturity (paper-only, research code, production-ready)?
- **[UNVERIFIED]** Does it require custom kernels, specific GPU architectures, or modified model weights?

## Relevance to local-llm-server

Relevance can only be assessed generically until the source is read. The following are evaluation criteria, not verified properties of DrawerLLM:

- **Memory footprint:** local-llm-server presumably targets constrained/consumer hardware; any technique that reduces VRAM/RAM per token (e.g., better KV-cache handling or quantization) would be directly relevant. **[UNVERIFIED]** whether DrawerLLM does this.
- **Throughput/latency:** token generation speed and time-to-first-token matter for a local serving stack. **[UNVERIFIED]** whether DrawerLLM improves either.
- **Compatibility:** relevance depends on whether it works with the model formats and runtimes local-llm-server uses (e.g., GGUF/safetensors, llama.cpp/vLLM-style backends). **[UNVERIFIED]**.
- **Operational complexity:** a research-grade dependency with custom kernels may be a poor fit for a maintainable local server. **[UNVERIFIED]**.

## Potential improvements

Speculative only — none of these are grounded in verified DrawerLLM behavior:

- **[UNVERIFIED]** If DrawerLLM is a memory-management or caching technique, it could inform local-llm-server's KV-cache or context-window strategy.
- **[UNVERIFIED]** If it is a quantization or compression approach, it could enable larger models on the same local hardware.
- **[UNVERIFIED]** If it is a serving-engine optimization, benchmarking it against the current local-llm-server backend could reveal low-effort wins.
- Regardless of DrawerLLM's actual nature, the spike process itself suggests an improvement: add a "source fetched and archived" checklist item to the trends-digest workflow so future spikes start from verified material instead of a dead fetch.

## Recommendation

**Do not adopt, prototype, or cite DrawerLLM yet.** The single source could not be retrieved, so there is no evidence base for any technical claim. Recommended next steps:

1. Re-fetch the Lobsters page (and follow through to the linked paper/repo); archive the URL and key quotes in this file.
2. Replace every **[UNVERIFIED]** tag with verified facts or delete the line.
3. Only then assess fit against local-llm-server's actual constraints (hardware targets, model formats, runtime) and decide whether to prototype.

Until step 1–2 are done, this document is a placeholder that records intent and open questions, not an evaluation.
