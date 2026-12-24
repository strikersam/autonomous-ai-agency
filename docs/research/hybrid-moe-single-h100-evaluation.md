# Hybrid linear/sparse-attention MoE on one H100 — deployment evaluation

Subject model: a Qwen4-35B-A3B-class hybrid MoE, ~35B total parameters, ~3B active per
token, mixing a linear/recurrent attention stream with sparse (windowed or top-k)
full attention on a fraction of layers. Question answered here: what does that shape
actually cost to *serve* on a single 80 GB H100, and what would this repo have to
measure before anyone trusted a number?

Status: analysis only. No runtime behaviour in this repo changes, and no serving
number in this note was measured on hardware. Everything below is a footprint
estimate or a statement about which code would own a measurement.

## 1. Where the bytes actually live

An 80 GB H100 gives roughly 75–78 GB of usable HBM after context and driver
reserve. Budget in three buckets.

| Bucket | Sizing rule | 35B-A3B at BF16 | at FP8 | at 4-bit |
|---|---|---|---|---|
| Dense/resident weights | total params × bytes/param | ~70 GB | ~35 GB | ~18–20 GB |
| KV cache | seqs × ctx × layers_with_full_attention × heads × head_dim × 2 (K+V) × bytes | see §2 | | |
| Activations / scratch | bounded by one forward at max batch × max ctx | small vs weights | | |

The first row is the one people get wrong: **the active-parameter count does not
shrink weight residency.** MoE sparsity is a compute and bandwidth property, not a
storage property. Routing decides which experts read a token, not which experts
must be resident; every expert has to be loadable in the worst case, and at any
real batch size the union of experts touched across a batch approaches the whole
set. So ~35B must be resident in full (3B active only tells you the per-token FLOPs
and the per-token weight *bandwidth* you stream). The only levers on this row are
precision and offload, not sparsity.

Consequence: at BF16 the weights alone are ~70 GB and the model does not fit
alongside a useful context. FP8 or 4-bit is not an optimisation here, it is the
admission ticket.

## 2. Why hybrid attention does not save as much as it looks

A linear/recurrent stream carries a fixed-size state per sequence (per layer):
it does not grow with context length. Sparse/full-attention layers keep a normal
KV cache that grows linearly with context. So total KV is:

```
KV(seq, ctx) = linear_state_bytes  +  n_full_layers * ctx * heads * head_dim * 2 * bytes
```

Three deployment consequences:

- **Long context is where the hybrid pays off**, and only for the layers that are
  actually full attention. If 3 of every 4 layers are linear, full-attention KV is
  ~25% of a dense-attention model's — but the linear state is a *floor* that does
  not go away, and it is paid per sequence, not per token. That makes short
  contexts with high concurrency the good case and one very long sequence the bad
  case: 1 long sequence costs about what a dense model costs, minus a constant.
- **Recurrence kills prefix caching for the linear layers.** A dense attention
  prefix cache is reusable across requests that share a prefix; a recurrent state
  is only reusable for an exact-prefix match and cannot be partially shared or
  evicted independently of the request. Anything in this repo that assumes a
  shareable prompt prefix cache is optimistic by the fraction of hybrid layers.
- **Decoding throughput is not bound by KV bandwidth in the way dense decode is.**
  With ~3B active, the per-token weight stream is small; the ceiling moves toward
  expert-gather bandwidth and routing overhead, which is a gather/scatter pattern
  (irregular, hurts when experts scatter across devices or when batch is small).

## 3. Single-H100 serving ceilings

Not measured, but bounded by the arithmetic above:

- **Fit is a precision decision.** FP8 weights (~35 GB) leave ~40 GB for KV; a
  4-bit build (~18–20 GB) leaves ~55 GB. That gap is most of the achievable
  concurrency.
- **Concurrency × context is a hyperbola**, not a table. Doubling context halves
  the batches you can hold; the hybrid shape flattens that hyperbola by roughly
  the full-attention layer fraction, and nothing else.
- **Active parameters buy decode latency, not density.** Expect better
  tokens/s/sequence than a dense 35B, and *worse* aggregate tokens/s per GB of HBM
  than a dense model of the same total size, because you pay full residency for
  sparse compute. That is the trade to state to anyone proposing this model as a
  cost saving on one GPU.
- **The failure mode is not OOM, it is tail latency.** Irregular expert gather plus
  per-sequence recurrent state makes batching efficiency more sensitive to request
  length spread than a dense model. Batching policy matters more than kernel speed.

## 4. What this repo would have to own to measure any of it

This repo has no throughput, tokens/s or KV-cache-footprint benchmark. The honest
answer to "what measures this" is: nothing today, and these are the files that
would own each measurement if it were built.

| Measurement | Owner | What is missing |
|---|---|---|
| Weight residency by quantisation | `packages/ai/local_inference.py` (quantisation selection), `config/llm/models.yaml` (per-model precision) | no resident-bytes figure is recorded anywhere |
| KV / recurrent state footprint vs context | `docs/llm-internals/inference/kv-cache.md`, `docs/llm-internals/inference/quantization.md` | docs describe mechanism, no size formula or table |
| Throughput, latency, concurrency sweep | `audit/performance-analysis.md` | audit narrative only; no harness, no `tokens_per_second` symbol exists in the tree |
| Routing/expert-gather cost | nothing | no MoE code in this repo; would need a new module and a real GPU |

So: **every serving claim about a hybrid MoE on one H100 is currently unbacked by
this codebase**, including any claim in a changelog entry. That is the finding.

## 5. Deliberately out of scope

- No benchmark harness, no new package, no model card. Building one without an
  H100 to run it on would produce invented numbers.
- No tensor/expert parallelism, no multi-GPU or CPU-offload analysis — the goal
  is one H100.
- No speculative decoding, no MoE-specific kernel work.
- No measured tokens/s figure anywhere in this note. The moment one exists it
  belongs in `audit/performance-analysis.md` with the run that produced it, not
  here.

Follow-up, if someone wants numbers: add the concurrency×context sweep to
`audit/performance-analysis.md`, driven from `config/llm/models.yaml`, and record
the resident-bytes column in `docs/llm-internals/inference/quantization.md`.
