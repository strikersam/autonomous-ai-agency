# DSparse Evaluation Report

## 1. Paper Summary (DSparse)

**DSparse** is a speculative-decoding technique for LLM inference that accelerates generation by using a small **draft model** to propose multiple tokens in parallel, then verifying them with the **target model** in a single forward pass. Key ideas:

- **Draft model**: A much smaller model (often a distilled or pruned variant of the target) runs autoregressively to generate a sequence of candidate tokens.
- **Target model verification**: The large target model processes all candidate tokens in one parallel forward pass, computing logits for each position.
- **Acceptance / rejection**: Each draft token is accepted if it matches the target model's argmax (or sampled) token at that position; the first mismatch terminates the accepted prefix, and the target model emits a correction token.
- **Speedup**: When the draft model's acceptance rate is high, several tokens are produced per target-model forward pass, reducing wall-clock latency versus pure autoregressive decoding.
- **KV-cache interaction**: Both draft and target models maintain KV caches. The draft model's KV cache grows as it proposes tokens; the target model reuses its KV cache for the shared prefix and only computes the new candidate positions.

The paper emphasizes that speculative decoding is most effective when (a) the draft model is fast, (b) the draft and target distributions are similar (high acceptance), and (c) the KV-cache memory footprint can accommodate the extra draft tokens without eviction pressure.

## 2. Repository Code Comparison

### Relevant files found

- `agent/inference_cache.py` — LLM inference caching layer (exact-match, TTL, prefix-aware keys, disk persistence, LRU eviction).
- `packages/ai/response_cache.py` — response caching in the AI package.
- `agent/cached_llm.py` — LLM call wrapper with caching.
- `docs/llm-internals/README.md` — KV-cache internals documentation.

### What the repository implements

The repository's inference-caching code (`agent/inference_cache.py`) is a **prompt/response cache**, not a speculative-decoding engine:

| Feature | DSparse paper | Repository (`agent/inference_cache.py`) |
|---|---|---|
| Draft model | Small model proposes tokens in parallel | Not present |
| Target verification | Single forward pass over all candidates | Not present |
| Accept/reject logic | Token-by-token comparison vs target argmax | Not present |
| KV-cache reuse | Draft and target KV caches share prefix | Prefix-aware cache *keys* only (message-level hashing) |
| Parallel decode | Multiple tokens per target forward pass | Not present |
| Persistence | KV tensors cached in GPU memory | Disk JSON cache of full responses |
| Granularity | Token-level KV reuse | Whole-prompt/response exact-match caching |
| Determinism requirement | Works with sampling/temperature | Caches best at temperature=0; warns on non-deterministic calls |

The repository's KV-cache documentation (`docs/llm-internals/README.md`) describes standard autoregressive KV caching (cache K and V per layer so each generation step is O(T) instead of O(T²)), but there is **no draft-model code, no speculative verification loop, and no token-level parallel decoding** anywhere in the searched codebase.

### Architectural gap

DSparse requires co-design of the draft and target models at the **model-inference level**: a draft forward pass, a target verification pass, and an accept/reject controller that splices accepted tokens and emits corrections. The repository instead operates at the **application/LLM-call level**: it hashes entire message lists, stores full responses on disk, and returns cached completions on exact or prefix matches. It does not touch KV tensors, attention heads, or per-layer cache memory.

## 3. Evaluation

DSparse is a model-level speculative decoding optimization that depends on a draft/target model pair and token-level KV-cache sharing. The repository's caching layer is a higher-level, prompt-level exact/prefix response cache with TTL and disk persistence. The two operate at different layers of the stack and address different problems:

- DSparse reduces **per-token latency** during generation by verifying multiple draft tokens in one target pass.
- The repository cache reduces **repeat-call cost** by returning previously computed full responses.

Because the repository has no draft model, no speculative verification loop, and no token-level KV-cache integration, DSparse's methodology cannot be directly adopted or compared against an existing implementation in this codebase. There is no speculative decoding / KV-cache speculative code to evaluate DSparse against.

## Verdict

NOT USEFUL

The DSparse paper describes speculative decoding with a draft/target model pair and token-level KV-cache reuse. The repository implements only a prompt-level inference response cache (`agent/inference_cache.py`) with no draft model, no speculative verification, and no token-level KV-cache integration. DSparse is not applicable to the repository's current architecture.