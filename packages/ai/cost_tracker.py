"""Per-model cost attribution for the LLM provider router.

Maintains in-memory per-model token and cost aggregates so operators can see
which models are consuming the most spend.  The store is best-effort (no
persistence across restarts, no locking) and is never on the critical path —
all accounting is fire-and-forget.

Cost table (USD per million tokens) is approximate and covers the free/low-cost
providers this platform uses.  Operators can override via ``MODEL_COST_INPUT``
and ``MODEL_COST_OUTPUT`` env vars (comma-separated ``model_id=price`` pairs).

Usage:
    from packages.ai.cost_tracker import record_usage, get_stats, clear_stats

    record_usage("gpt-4o-mini", provider_id="openai", prompt_tokens=1200, completion_tokens=80)
    stats = get_stats()  # {"gpt-4o-mini": {"calls": 1, "prompt_tokens": 1200, ...}}
"""
from __future__ import annotations

import logging
import os
from collections import defaultdict
from typing import Any

# Re-exported: callers import these from cost_tracker.
from packages.ai.usage_tokens import (  # noqa: F401
    _usage_int,
    anthropic_prompt_tokens,
    cache_write_surcharge_tokens,
    cached_prompt_tokens,
    usage_counts,
)

log = logging.getLogger("llm-cost-tracker")

# ── Per-million-token cost table (USD) ────────────────────────────────────────
# Pricing as of 2026-09-06; free-tier providers are listed at $0.00.
# Anthropic source: platform.claude.com/docs/en/about-claude/pricing
_DEFAULT_COST_TABLE: dict[str, tuple[float, float]] = {
    # (input_per_M, output_per_M)
    # --- NVIDIA NIM (free tier) ---
    "meta/llama-4-maverick-17b-128e-instruct": (0.0, 0.0),
    "meta/llama-4-scout-17b-16e-instruct": (0.0, 0.0),
    "meta/llama-3.3-70b-instruct": (0.0, 0.0),
    "nvidia/llama-3.1-nemotron-70b-instruct": (0.0, 0.0),
    "deepseek-ai/deepseek-r1": (0.0, 0.0),
    "z-ai/glm-5.2": (0.0, 0.0),
    "nvidia/nemotron-3-super-120b-a12b": (0.0, 0.0),
    # Mistral NeMo-Tron on NVIDIA NIM — Mistral NeMo 12B instruction-tuned by NVIDIA.
    "mistralai/mistral-nemotron": (0.0, 0.0),
    # Nemotron 3 Ultra 550B on NVIDIA NIM — intermittent (404'd on some probes).
    "nvidia/nemotron-3-ultra-550b-a55b": (0.0, 0.0),
    "nvidia/nemotron-3.5-super-vl-120b-a12b": (0.0, 0.0),
    # DeepSeek V4 Pro — live in NIM catalog Aug 2026 (free tier).
    "deepseek-ai/deepseek-v4-pro": (0.0, 0.0),
    # --- TokenIn (tokenin.my.id, free frontier gateway) ---
    # All ids are the gateway's own free-tier aliases (`myt/...-free`) for
    # frontier models it re-serves at no cost — not the underlying paid
    # models. Explicit here because the fuzzy substring fallback below would
    # otherwise match e.g. "myt/claude-opus-4-8-free" against the paid
    # "claude-opus-4-8" entry and "myt/gpt-5.6-sol-free" against the paid
    # "gpt-5.6-sol" entry, billing free traffic at $5+/MTok.
    "myt/glm-5.3-free": (0.0, 0.0),
    "myt/deepseek-v4-pro-free": (0.0, 0.0),
    "myt/MiniMax-M3-free": (0.0, 0.0),
    "myt/mimo-v2.5-free": (0.0, 0.0),
    "myt/qwen3.8-max-free": (0.0, 0.0),
    "myt/kimi-k3-free": (0.0, 0.0),
    "myt/gemini-3.5-flash-free": (0.0, 0.0),
    "myt/grok-4.6-free": (0.0, 0.0),
    "myt/gpt-5.6-sol-free": (0.0, 0.0),
    "myt/claude-opus-4-8-free": (0.0, 0.0),
    # --- Cerebras (free/paid tier) ---
    # Probed 2026-08-29: this account's catalogue is exactly these two. The
    # three ids that were here — qwen-3-coder-480b, llama-3.3-70b,
    # llama-3.1-8b — all answer 404.
    # gpt-oss-120B — Cerebras's 120B OSS model, ~3000 tok/s (Aug 2026).
    "gpt-oss-120b": (0.85, 1.20),
    # Rate not established: the account returns 402, so nothing has been
    # billed to read a rate off. Zero matches every other free-tier entry here
    # and the documented default for an unlisted model, so it adds no claim.
    "gemma-4-31b": (0.0, 0.0),
    # --- Groq (free/paid tier) ---
    "llama-3.3-70b-versatile": (0.0, 0.0),
    "deepseek-r1-distill-llama-70b": (0.0, 0.0),
    "llama-3.1-8b-instant": (0.0, 0.0),
    # Kimi K2 on Groq — Moonshot AI MoE, ~1M context. Groq self-serve pricing:
    # $1.00/$3.00 per MTok (most expensive self-serve model on Groq Sep 2026).
    # Source: Groq pricing aggregators, 2026-09-22.
    "moonshotai/kimi-k2-instruct": (1.0, 3.0),
    # Qwen3 32B on Groq — strong coder, free tier (Aug 2026).
    "qwen-qwq-32b": (0.0, 0.0),
    # GPT-OSS 120B / 20B — served on both NVIDIA NIM and Groq free tier.
    "openai/gpt-oss-120b": (0.0, 0.0),
    "openai/gpt-oss-20b": (0.0, 0.0),
    # NVIDIA NIM free tier; probed 2026-11-14 (run 43619238209).
    "mistralai/mistral-large-4-1t-a52b": (0.0, 0.0),
    # NVIDIA NIM free tier; probed 2026-12-22 (run 51170313298).
    "thinkingmachines/inkling-2-small": (0.0, 0.0),
    "poolside/laguna-xs-2.1": (0.0, 0.0),
    # GPT-OSS-Safeguard: OpenAI safety-reasoning models (Oct 2025). Fine-tuned
    # from gpt-oss-20b / gpt-oss-120b respectively; purpose-built for safety
    # classification — follows explicit user-provided policies and explains
    # decisions. Not in routing candidates (specialised, not general-purpose).
    # safeguard-20b: GroqCloud at 1000+ t/s, context 131K, 65K output.
    # Pricing source: console.groq.com/docs/model/openai/gpt-oss-safeguard-20b, 2026-10-02.
    "openai/gpt-oss-safeguard-20b": (0.075, 0.30),
    # safeguard-120b: Amazon Bedrock / Opper; not on Groq self-serve as of 2026-10-02.
    # Pricing source: futureagi.com/llm-cost-calculator/bedrock, 2026-10-02.
    "openai/gpt-oss-safeguard-120b": (0.15, 0.60),
    # Amazon Bedrock gpt-oss (OpenAI-compatible endpoint), on-demand standard
    # tier, per 1M tokens (checked 2026-10-04).
    "openai.gpt-oss-120b-1:0": (0.15, 0.60),
    "openai.gpt-oss-20b-1:0": (0.07, 0.30),
    # Qwen3 Coder Next on Bedrock (Mantle endpoint), per 1M tokens (checked 2026-10-04).
    "qwen.qwen3-coder-next": (0.50, 1.20),
    # --- Google Gemini ---
    # Gemini 2.5 Flash: AI Studio free tier for low-RPM usage; usage through
    # the paid API is charged at $0.075/$0.30 per MTok (non-thinking, ≤200K).
    # This repo routes through the free tier; tracking at $0 until an account
    # with a billing relationship is configured.
    "gemini-2.5-flash": (0.0, 0.0),
    "gemini-2.0-flash": (0.0, 0.0),
    # Gemini 2.5 Pro: paid model used by the "google" BRAIN_PRESET as planner
    # and judge. Tiered pricing — $1.25/$10.0 per MTok (≤200K-token requests),
    # $2.50/$15.0 (>200K). Lower bound tracked here; the router does not model
    # per-request tiers. Source: ai.google.dev/pricing, 2026-09-11.
    "gemini-2.5-pro": (1.25, 10.0),
    # Gemini 3.x family (Aug–Sep 2026). Source: ai.google.dev/pricing, 2026-09-13.
    # 3.1 Pro: frontier reasoning, $2.00/$12.00 per MTok (≤200K lower bound).
    # OpenRouter ID: google/gemini-3.1-pro-preview (released 2026-02-19).
    # Sources: openrouter.ai/google/gemini-3.1-pro-preview,
    #          typingmind.com/guide/openrouter/gemini-3.1-pro-preview, 2026-11-07.
    "gemini-3.1-pro": (2.0, 12.0),
    "google/gemini-3.1-pro-preview": (2.0, 12.0),  # OpenRouter router ID
    # 3.5 Flash Lite: cheapest tier, $0.30/$2.50 per MTok.
    "gemini-3.5-flash-lite": (0.30, 2.50),
    # 3.7 Flash / 3.8 Flash: introductory $0.75/$3.75 through 2026-12-31;
    # standard $1.50/$7.50 from 2027-01-01. Intro price tracked here.
    "gemini-3.7-flash": (0.75, 3.75),
    "gemini-3.8-flash": (0.75, 3.75),
    # Gemini 4 Argon (GA 2026-10-13): $2.00/$10.00 per MTok introductory (through
    # 2026-11-30); standard $4.00/$20.00 from 2026-12-01. Cached input $0.10/MTok
    # (5 % of input rate — see _CACHE_READ_FRACTIONS overrides). 1M context.
    # Supports tool calling, streaming, JSON mode.
    # Sources: openrouter.ai/google/gemini-4-argon, computingforgeeks.com/
    #          gemini-4-argon-released-features-benchmarks/, eesel.ai/blog/
    #          gemini-4-argon-pricing, 2026-10-25.
    "gemini-4-argon": (2.0, 10.0),            # Google direct API ID; intro price
    "google/gemini-4-argon": (2.0, 10.0),     # OpenRouter ID; same pricing
    # --- Gemini 4 Carbon (declared 2026-10-31, unprobed, explicit-only) ---
    # Rate as declared in config/llm/models.yaml ($4.00/$20.00 per MTok);
    # an estimate until catalogue-probe.yml sees a live 200 on this account.
    "gemini-4-carbon": (4.0, 20.0),
    # --- Gemini 4 Neon (declared 2026-11-18, explicit-only) ---
    # Released 2026-11-18. Mid-tier Gemini 4 variant with 1M-token context.
    # Pricing: $3.00/$15.00 per MTok. Cache reads: 5 % of input rate.
    # Sources: openrouter.ai/google/gemini-4-neon, 2026-11-28.
    # Unprobed: an estimate until catalogue-probe.yml sees a live 200 on this account.
    "gemini-4-neon": (3.0, 15.0),
    "gemini4-neon": (3.0, 15.0),  # catalogue alias
    "google/gemini-4-neon": (3.0, 15.0),
    # --- Gemini 4 Hydrogen (declared 2026-11-12, explicit-only) ---
    # Released 2026-11-12. Economy Gemini 4 variant with 1M-token context.
    # Pricing: $1.50/$7.50 per MTok. Cache reads: 5 % of input rate.
    # Sources: openrouter.ai/google/gemini-4-hydrogen, 2026-11-28.
    # Unprobed: an estimate until catalogue-probe.yml sees a live 200 on this account.
    "gemini-4-hydrogen": (1.5, 7.5),
    "gemini4-hydrogen": (1.5, 7.5),  # catalogue alias
    "google/gemini-4-hydrogen": (1.5, 7.5),
    # --- Anthropic (paid) — Claude 5 family + Sonnet 4.x / Opus 4.x ---
    # Prices verified from platform.claude.com/docs/en/about-claude/pricing 2026-09-06.
    "claude-opus-5": (5.0, 25.0),          # Opus 5 — $5/$25 per MTok
    "claude-opus-5-5": (4.0, 20.0),        # Opus 5.5 — $4/$20 per MTok (released 2026-09-22; 20% cheaper than Opus 5)
    "claude-opus-5-5-20260922": (4.0, 20.0),  # Opus 5.5 versioned ID
    "claude-sonnet-5": (2.0, 10.0),        # Sonnet 5 — $2/$10 per MTok (introductory price made permanent 2026-09-01)
    "claude-sonnet-5-20260501": (2.0, 10.0),
    "claude-sonnet-5-5": (2.0, 10.0),     # Sonnet 5.5 — $2/$10 per MTok (released 2026-09-29; cache reads 5 % — see _CACHE_READ_FRACTIONS)
    "claude-sonnet-5-5-20260929": (2.0, 10.0),  # Sonnet 5.5 versioned ID
    "claude-fable-5": (10.0, 50.0),        # Fable 5 — $10/$50 per MTok (gated flagship)
    "claude-fable-5-1": (10.0, 50.0),      # Fable 5.1 — $10/$50; cache reads 2.5 % (see _CACHE_READ_FRACTIONS)
    "claude-fable-5-2": (8.0, 40.0),       # Fable 5.2 — $8/$40; ~20 % cheaper than 5.1; cache reads 2.5 % (added 2026-11-16)
    "claude-mythos-5": (10.0, 50.0),       # Mythos 5 — same as Fable 5 (restricted)
    "claude-mythos-5-1": (10.0, 50.0),     # Mythos 5.1 — $10/$50; cache reads 2.5 % (see _CACHE_READ_FRACTIONS)
    "claude-mythos-5-2": (8.0, 40.0),      # Mythos 5.2 — $8/$40; same as Fable 5.2 (restricted; added 2026-11-16)
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-sonnet-4-5": (3.0, 15.0),        # Sonnet 4.5 — $3/$15 per MTok (same tier as 4.6)
    "claude-opus-4-8": (5.0, 25.0),        # Opus 4.8 — $5/$25 per MTok (same tier as Opus 5)
    "claude-opus-4-7": (5.0, 25.0),        # Opus 4.7 — $5/$25 per MTok
    "claude-opus-4-6": (5.0, 25.0),        # Opus 4.6 — $5/$25 per MTok
    "claude-haiku-5-5": (0.10, 0.50),       # Haiku 5.5 — $0.10/$0.50 per MTok (released 2026-10-07; 1M context, 128K output)
    "claude-haiku-5-5-20261007": (0.10, 0.50),  # Haiku 5.5 versioned ID
    "claude-haiku-4-5-20251001": (1.0, 5.0),
    "claude-haiku-4-5": (1.0, 5.0),        # Haiku 4.5 — $1/$5 per MTok
    "claude-3-5-sonnet-20241022": (3.0, 15.0),
    "claude-3-5-haiku-20241022": (0.8, 4.0),
    # --- OpenAI (paid) — GPT-5.5 family (May 2026) ---
    # Source: platform.openai.com/docs/models, openrouter.ai/openai/gpt-5.5, 2026-10-04.
    # 1,050,000-token context; 128K max output. gpt-5.5-pro is the extended-thinking
    # variant at $30/$180 per MTok. Not yet on NVIDIA NIM; entries cover
    # direct-OpenAI or proxied usage via OpenRouter.
    "gpt-5.5": (5.0, 30.0),               # GPT-5.5 — $5/$30 per MTok
    "gpt-5.5-pro": (30.0, 180.0),         # GPT-5.5-pro (extended thinking) — $30/$180 per MTok
    # --- OpenAI (paid) — GPT-5.6 family (GA July 9 2026) + legacy ---
    "gpt-5.6-sol": (5.0, 30.0),            # Sol: complex reasoning/coding, o3 successor
    "gpt-5.6-terra": (1.5, 7.5),           # Terra: balanced/lower cost
    "gpt-5.6-luna": (0.5, 2.0),            # Luna: fast/high-volume
    # --- OpenAI Realtime 2.1 family (October 2026) ---
    # Text-input pricing only (audio billed separately via Realtime API).
    # Source: developers.openai.com/api/docs/models, 2026-10-04.
    # Context: 128K tokens; max output: 32K tokens. WebRTC / WebSocket / SIP.
    "gpt-realtime-2.1": (4.0, 24.0),       # Realtime 2.1 — $4/$24 per MTok (text)
    "gpt-realtime-2.1-mini": (0.60, 2.40), # Realtime 2.1 Mini — $0.60/$2.40 per MTok (text)
    # --- OpenAI (paid) — GPT-6 family (September 2026) ---
    # Source: platform.openai.com/docs/models, 2026-09-30. Not yet on NVIDIA NIM;
    # entries here cover direct-OpenAI or proxied usage via OpenRouter/similar.
    "gpt-6-astra": (10.0, 50.0),           # Astra: frontier reasoning, $10/$50 per MTok (released Sept 4)
    "gpt-6-luna": (0.1, 0.5),              # Luna: fast/high-volume, $0.1/$0.5 per MTok (released Sept 22)
    "gpt-6.1-sol": (2.0, 10.0),            # gpt-6.1-sol: $2/$10 per MTok (released Sept 29)
    "openai/gpt-6.1-sol": (2.0, 10.0),    # OpenRouter path — same pricing
    # --- OpenAI (paid) — GPT-6.1 Terra (added 2026-10-30) ---
    # Released 2026-10-26. Cost-efficient tier model optimised for computer use
    # and agentic work; substantial improvement over GPT-5.6 Terra in coding,
    # desktop interaction and factuality.
    # Context: 1,050,000 tokens; max output: 128K tokens.
    # Pricing: $1.00/$5.00 per MTok (standard short context ≤272K);
    #          long-context tier (>272K): $2.00/$7.50 per MTok.
    # Cached input: $0.05/MTok (5 % of standard $1.00/MTok input rate).
    # Tool calling goes through the Responses API.
    # Sources: openrouter.ai/openai/gpt-6.1-terra,
    #          requesty.ai/models/openai/gpt-6.1-terra, 2026-10-30.
    "gpt-6.1-terra": (1.0, 5.0),          # direct OpenAI API id
    "openai/gpt-6.1-terra": (1.0, 5.0),  # OpenRouter router id
    # --- OpenAI GPT-6.2 Astra (declared 2026-11-17, explicit-only) ---
    # Released 2026-11-17. Successor to GPT-6 Astra; flagship reasoning model.
    # Context: 1,050,000 tokens. Max output: 128,000 tokens.
    # Pricing: $8.00/$40.00 per MTok. Cache reads: 5 % of input rate.
    # Long-context tier (>272K): $16.00/$60.00 per MTok.
    # Sources: openrouter.ai/openai/gpt-6.2-astra, 2026-11-28.
    # Unprobed: an estimate until catalogue-probe.yml sees a live 200 on this account.
    "gpt-6.2-astra": (8.0, 40.0),
    "gpt6.2-astra": (8.0, 40.0),  # catalogue alias
    "openai/gpt-6.2-astra": (8.0, 40.0),
    # --- OpenAI GPT-6.2 Sol (declared 2026-11-17, explicit-only) ---
    # Released 2026-11-17. Efficient variant of GPT-6.2 family.
    # Context: 1,050,000 tokens. Max output: 128,000 tokens.
    # Pricing: $2.00/$10.00 per MTok. Cache reads: 5 % of input rate.
    # Long-context tier (>272K): $4.00/$15.00 per MTok.
    # Sources: openrouter.ai/openai/gpt-6.2-sol, 2026-11-28.
    # Unprobed: an estimate until catalogue-probe.yml sees a live 200 on this account.
    "gpt-6.2-sol": (2.0, 10.0),
    "gpt6.2-sol": (2.0, 10.0),  # catalogue alias
    "openai/gpt-6.2-sol": (2.0, 10.0),
    # --- Moonshot AI / Kimi K3.1 Pro (added 2026-10-30) ---
    # Released 2026-10-23. Successor to Kimi K3 with a larger parameter count
    # and improved coding, reasoning, and long-context retrieval.
    # Context: 1,048,576 tokens. Supports function calling, streaming, JSON mode.
    # Pricing: $2.00/$10.00 per MTok.
    # Previously deferred (row 105) pending confirmed API ID; confirmed 2026-10-30
    # via openrouter.ai/moonshotai/kimi-k3.1-pro.
    # Sources: openrouter.ai/moonshotai/kimi-k3.1-pro, 2026-10-30.
    "kimi-k3.1-pro": (2.0, 10.0),         # Moonshot direct API id
    "moonshotai/kimi-k3.1-pro": (2.0, 10.0),  # OpenRouter router id
    # --- Inception / Mercury 3 (added 2026-10-30) ---
    # Released 2026-10-16 to 2026-10-19 (sources differ). Inception's third-gen
    # diffusion-based language model; 1M-token context, 131K max output.
    # Pricing: $0.10/$0.35 per MTok. Cached input ~90 % discount → $0.01/MTok
    # (10 % of input rate). Available on Inception API, OpenRouter, Baseten, Vercel.
    # Inception API offers 100 M free tokens (limited-time promotion).
    # Sources: openrouter.ai/inception/mercury-3, mindstudio.ai/blog/mercury-3-pricing-api,
    #          computeprices.com/models/mercury-3, 2026-10-30.
    "inception/mercury-3": (0.10, 0.35),  # OpenRouter router id
    # --- xAI / Grok ---
    # Grok 4.7 released 2026-09-21. $2.00/$6.00 per MTok (<200K tier);
    # 500K context window. xAI's recommended model for coding and agents.
    # No xAI gateway provider in this deployment yet — reach via direct
    # xAI API (model id: grok-4.7) or OpenRouter (x-ai/grok-4.7).
    # Sources: docs.x.ai/developers/grok-4-7, eesel.ai/blog/grok-4-7-pricing,
    # openrouter.ai/x-ai/grok-4.7, 2026-10-06.
    "grok-4.7": (2.0, 6.0),
    "x-ai/grok-4.7": (2.0, 6.0),
    # --- Meta / Muse Wonder (added 2026-10-24) ---
    # Released 2026-10-12. Meta's first pay-as-you-go frontier model, positioned
    # for agentic coding (long tool-use chains, multi-step debugging, large repos).
    # 1,048,576-token context. Supports function calling, streaming, JSON mode.
    # Pricing: $4.00/$20.00 per MTok; cached input $0.20/MTok (5 % of input rate).
    # Preview tier — Meta is the only host on OpenRouter; no competing provider.
    # Sources: openrouter.ai/meta/muse-wonder, computeprices.com/providers/
    # openrouter/models/muse-wonder, eesel.ai/blog/meta-muse-wonder, 2026-10-24.
    "muse-wonder-1.0": (4.0, 20.0),       # Meta Model API canonical ID
    "meta/muse-wonder": (4.0, 20.0),       # OpenRouter router ID
    # --- Tencent Hy4 (added 2026-11-07) ---
    # Released 2026-08-28 on OpenRouter. Tencent's 770B MoE open-weight model.
    # 1,048,576-token context. Supports function calling, streaming, JSON mode.
    # Pricing: $0.83/$2.50 per MTok; cached input ~$0.042/MTok (≈5 % of input rate).
    # Served exclusively via OpenRouter (tencent/hy4-preview) on 7+ providers.
    # priority: 99 — explicit-only; unprobed on this account;
    # lower once catalogue-probe.yml sees a 200.
    # Sources: openrouter.ai/tencent/hy4-preview,
    #          eesel.ai/blog/tencent-hy4-pricing,
    #          llmreference.com/model/hy4-preview/openrouter, 2026-11-07.
    "tencent/hy4-preview": (0.83, 2.50),  # OpenRouter router ID
    "gpt-4o": (2.5, 10.0),
    "gpt-4o-mini": (0.15, 0.6),
    "o1": (15.0, 60.0),
    "o3": (10.0, 40.0),                    # Deprecating late August 2026; migrate to gpt-5.6-sol
    "o3-mini": (1.1, 4.4),
    # --- North Mini Code (local/OpenRouter free) ---
    "north-mini-code-1.0": (0.0, 0.0),
    # --- NVIDIA Nemotron 3.5 Super VL (OpenRouter free, added 2026-10-18) ---
    # 120B MoE multimodal model; free via OpenRouter ":free" tier.
    "nvidia/nemotron-3.5-super-vl:free": (0.0, 0.0),
    # --- DeepSeek ---
    "deepseek-chat": (0.27, 1.10),
    "deepseek-coder": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
    # DeepSeek V4.1-Flash (released 2026-09-10): $0.30/$1.20 per MTok peak.
    # Off-peak is half; cache-hit is 1/50th. Using peak as the conservative floor.
    # Source: api-docs.deepseek.com/quick_start/pricing, 2026-09-18.
    "deepseek-flash": (0.30, 1.20),
    # --- DeepSeek V4 Flash 0731 on OpenRouter (added 2026-11-08) ---
    # Released 2026-07-31; appeared on OpenRouter in early November 2026.
    # 1,048,576-token context. Priced under "deepseek" namespace on OpenRouter.
    # This is a router id, not one endpoint: OpenRouter serves it from ~29 active
    # endpoints whose standard rates run from $0.043/$0.140 (Relace) to
    # $0.130/$0.300 (Baseten fp8, Wafer fast). Priced at the top of that mainstream
    # band so an estimate never understates spend when the router lands on a
    # costlier endpoint: DeepInfra is the cheapest ($0.060/$0.180) and DigitalOcean
    # lists $0.119/$0.238.
    # Sources: openrouter.ai/deepseek/deepseek-v4-flash-0731 (per-provider table),
    # afit.ai/prices/models/deepseek/deepseek-v4-flash-0731, 2026-11-11.
    # Settled 2026-11-12: the band top is the decision, not a placeholder. An
    # estimate that is too high only over-reserves; one that is too low lets a
    # task run past its budget unseen. Do not "correct" this to a single
    # endpoint's rate (DigitalOcean's $0.119/$0.238) without changing that
    # policy: MODEL_COST_INPUT / MODEL_COST_OUTPUT are the exact-rate overrides.
    "deepseek/deepseek-v4-flash-0731": (0.130, 0.300),  # OpenRouter router ID
    # --- Groq: Llama 4 Scout 17B 16E (added 2026-10-04) ---
    # Distinct from NVIDIA NIM's free "meta/llama-4-scout-17b-16e-instruct" ($0/$0).
    # Groq serves this as "meta-llama/llama-4-scout-17b-16e-instruct" (different prefix).
    # 128K context on Groq (full 10M window not available on LPU hardware), Preview tier.
    # Pricing: $0.11/$0.34 per MTok. Source: pricepertoken.com/pricing-page/model/
    # meta-llama-llama-4-scout, 2026-10-04.
    "meta-llama/llama-4-scout-17b-16e-instruct": (0.11, 0.34),
    # --- Groq: Meta Muse Spark Open (added 2026-10-17) ---
    # 816B/42B active MoE reasoning model. Groq limited preview (contact sales).
    # Market rate from Together AI / Fireworks AI: $1.25/$4.25 per MTok.
    # Source: console.groq.com/docs/model/meta-models/muse-spark-open, 2026-10-17.
    "meta-models/muse-spark-open": (1.25, 4.25),
    # --- Groq: Qwen 3.8 27B (added 2026-09-18) ---
    "qwen/qwen3.8-27b": (0.80, 4.00),
    # --- Groq: Qwen3.6 27B (added 2026-10-23) ---
    # Dense 27B successor to Qwen 3.8 27B (MoE). Released 2026-10-21 on Groq.
    # Reasoning + non-reasoning switching; supports vision, tool calling.
    # ~464 t/s on Groq LPU hardware. Pricing: $0.60/$3.00 per MTok.
    # Source: artificialanalysis.ai/models/qwen3-6-27b/providers, 2026-10-23.
    "qwen/qwen3.6-27b": (0.60, 3.00),
    # --- Mistral API (added 2026-09-19) ---
    # Pricing approximate; verify at mistral.ai/pricing before billing-sensitive use.
    # Mistral Large 4 ("Le Chonk", added 2026-10-09) — 1.05T MoE, 49B active.
    # Standard price $1.36/$4.18 per MTok; launch 50 % sale ended ~2026-10-22.
    # Open weights released 2026-10-29. Source: mistral.ai pricing capture 2026-10-22,
    # openrouter.ai/mistralai/mistral-large-4-0, 2026-11-06.
    "mistral-large-4-0": (1.36, 4.18),      # Mistral Large 4 — $1.36/$4.18 per MTok
    # OpenRouter alias for Mistral Large 4 (added 2026-11-08).
    # Same pricing as the direct Mistral API ID above.
    # Source: openrouter.ai/mistralai/mistral-large-4-0, 2026-11-08.
    "mistralai/mistral-large-4-0": (1.36, 4.18),  # OpenRouter router ID
    "mistral-large-latest": (3.00, 9.00),   # Mistral Large 2 — $3/$9 per MTok
    "mistral-small-latest": (0.10, 0.30),   # Mistral Small 3 — $0.10/$0.30 per MTok
    "codestral-latest": (0.30, 0.90),       # Codestral — $0.30/$0.90 per MTok
    "mistral-nemo": (0.15, 0.15),           # NeMo 12B — free/ultra-cheap tier
    # Devstral (added 2026-10-05) — estimated at Mistral Small's $0.10/$0.30;
    # not on the pricing page this was sourced from, so treat as an estimate.
    "devstral-latest": (0.10, 0.30),
    # Pixtral Large / Ministral family (added 2026-10-03).
    # Pricing source: mistral.ai/technology/#pricing, 2026-10-03.
    "pixtral-large-latest": (2.00, 6.00),   # Pixtral Large 124B — $2/$6 per MTok
    "ministral-8b-latest": (0.10, 0.10),    # Ministral 8B — flat $0.10 per MTok
    "ministral-3b-latest": (0.04, 0.04),    # Ministral 3B — flat $0.04 per MTok
    # --- Together AI (free tier, added 2026-09-19) ---
    "Llama-3.3-70B-Instruct-Turbo-Free": (0.0, 0.0),
    "Mixtral-8x7B-Instruct-v0.1-Free": (0.0, 0.0),
    # --- Google Gemini 1.5 (added 2026-09-19) ---
    # Pricing from ai.google.dev/pricing, 2026-09-19 (≤128K-token tier).
    "gemini-1.5-flash": (0.075, 0.30),     # Gemini 1.5 Flash
    "gemini-1.5-pro": (1.25, 5.00),        # Gemini 1.5 Pro
    # --- ZhipuAI / GLM (added 2026-09-20; GLM-5.3 family added 2026-10-19) ---
    # Free-credits trial plan; $0 until a billing relationship is confirmed.
    # Covers zhipu and zai providers (same model ids, different endpoints).
    # GLM-5.3 list price: $1.40/$4.40 per MTok; Flash: $0.15/$0.50 per MTok.
    "glm-5.3": (0.0, 0.0),         # free-credits trial (list $1.40/$4.40)
    "glm-5.3-flash": (0.0, 0.0),   # free-credits trial (list $0.15/$0.50)
    "glm-5.2": (0.0, 0.0),
    "glm-5.1": (0.0, 0.0),
    "glm-4": (0.0, 0.0),
    "glm-4-flash": (0.0, 0.0),
    "glm-4.5-flash": (0.0, 0.0),   # free on Z.ai
    "glm-4-air": (0.0, 0.0),
    # --- DashScope / Alibaba Qwen (added 2026-09-20) ---
    # Conservative CNY→USD floor from dashscope.aliyuncs.com/pricing, 2026-09-20.
    # Operators should verify before billing-sensitive use.
    "qwen-plus": (0.40, 1.20),             # Qwen2.5-Plus — balanced frontier
    "qwen-max": (2.40, 9.60),             # Qwen2.5-Max — highest capability
    "qwen-turbo": (0.05, 0.10),            # Qwen2.5-Turbo — fast / 1M context
    "qwen-coder-plus": (0.40, 1.20),       # Qwen2.5-Coder-Plus — code executor preset
    # --- MiniMax (added 2026-10-23) ---
    # MiniMax M3.1 Flash: lighter/cheaper successor to MiniMax M3. 1M context.
    # Weights open-sourced 2026-10-23. Supports tool calling.
    # Pricing: $0.15/$0.60 per MTok (cached: $0.015/$0.015 per MTok).
    # Source: techenclave.com/news/items/minimax-releases-m3-1-flash, 2026-10-23.
    "MiniMax-M3.1-Flash": (0.15, 0.60),
    # --- Moonshot / Kimi (added 2026-09-20; Kimi K3 added 2026-10-19) ---
    # Approximate pricing from platform.moonshot.cn/pricing, 2026-09-20.
    # Kimi K3 pricing: $3.00/$15.00 per MTok (Moonshot official, 2026-10-19).
    "kimi-k3": (3.0, 15.0),               # Kimi K3 list price; estimate until a probe confirms the id answers
    "moonshot-v1-8k": (1.40, 1.40),       # 8K context — cheapest/fastest
    "moonshot-v1-32k": (1.40, 1.40),      # 32K context — balanced
    "moonshot-v1-128k": (1.68, 1.68),     # 128K context — planner/judge preset
    # --- OpenAI embeddings ---
    "text-embedding-3-small": (0.02, 0.0),  # OpenAI text-embedding-3-small (no output cost)
    # --- Ollama (local, no cost) ---
    "deepseek-r1:32b": (0.0, 0.0),          # DeepSeek R1 32B (local Ollama)
    "qwen3-coder:30b": (0.0, 0.0),          # Qwen3 Coder 30B (local Ollama)
    "nomic-embed-text": (0.0, 0.0),         # Nomic Embed Text (local Ollama, embeddings)
    # --- Google Gemini Omni 1.1 Flash (added 2026-09-22) ---
    # Video generation / editing model — pricing not yet published; tracked at $0.
    "gemini-omni-1.1-flash": (0.0, 0.0),
    # --- Google Gemini Omni 1.2 Flash (added 2026-11-09) ---
    # Successor to Omni 1.1; released on OpenRouter 2026-11-05.
    # Text pricing: $1.50/$9.00 per MTok (confirmed openrouter.ai/google/gemini-omni-1.2-flash).
    # Sources: openrouter.ai/google/gemini-omni-1.2-flash, 2026-11-05.
    "gemini-omni-1.2-flash": (1.5, 9.0),
    "google/gemini-omni-1.2-flash": (1.5, 9.0),  # OpenRouter id
    # --- NVIDIA NIM: DeepSeek V4.1-Flash (added 2026-09-22) ---
    # Same model as deepseek-flash on the DeepSeek API, served via NIM for free.
    "deepseek-ai/deepseek-v4.1-flash": (0.0, 0.0),
    # --- Altare AI Platform (inference.altare.global, added 2026-12-11) ---
    # List prices from its live GET /v1/models. Kept last so these bare ids
    # never win a fuzzy match over an earlier, more specific key. glm-5.3 and
    # gpt-oss-120b are absent on purpose: those bare keys already price the
    # zhipu/zai and Cerebras routes (the table is keyed by model, not
    # provider). Altare lists them at $1.40/$4.40 and $0.35/$0.75.
    "deepseek-v4.1-flash": (0.30, 1.20),
    "qwen3.8-27b": (0.45, 3.20),
    "gemma-4-26b": (0.10, 0.30),
    "glm-4.7-flash": (0.0605, 0.40),
    "gpt-oss-20b": (0.20, 0.30),
    # --- SubQ (api.subq.ai, added 2026-12-18) ---
    # Savant 1.4 lists Free for input, cached input and output on its models
    # page. Its earlier list price was $0.10 / $0.50 per 1M; update if billed.
    "subq-savant-1.4": (0.0, 0.0),
    # --- Cloudflare Workers AI (added 2026-12-23) ---
    # Free within the daily allowance; past it the free plan refuses the call.
    "@cf/openai/gpt-oss-120b": (0.0, 0.0),
    "@cf/zai-org/glm-4.7-flash": (0.0, 0.0),
    "@cf/google/gemma-4-26b-a4b-it": (0.0, 0.0),
}


def _parse_env_cost_maps() -> tuple[dict[str, float], dict[str, float]]:
    """Parse MODEL_COST_INPUT / MODEL_COST_OUTPUT into per-side ``{model: rate}`` maps.

    Format: ``MODEL_COST_INPUT=gpt-4o=2.5,gpt-4o-mini=0.15``
            ``MODEL_COST_OUTPUT=gpt-4o=10.0,gpt-4o-mini=0.6``
    """
    maps: tuple[dict[str, float], dict[str, float]] = ({}, {})
    try:
        for var, side in (("MODEL_COST_INPUT", maps[0]), ("MODEL_COST_OUTPUT", maps[1])):
            for pair in os.environ.get(var, "").split(","):
                pair = pair.strip()
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    side[k.strip()] = float(v.strip())
    except Exception as exc:
        log.debug("MODEL_COST env override parse error (ignored): %s", exc)
    return maps


def _load_env_overrides() -> dict[str, tuple[float, float]]:
    """MODEL_COST_INPUT / MODEL_COST_OUTPUT overrides as ``{model: (in, out)}``; unset side 0.0."""
    in_map, out_map = _parse_env_cost_maps()
    return {
        model: (in_map.get(model, 0.0), out_map.get(model, 0.0))
        for model in set(in_map) | set(out_map)
    }


# Per-side operator rates from MODEL_COST_INPUT/OUTPUT, rebuilt with the table. Above a
# long-context threshold the side the operator set wins and the unset side keeps the tier rate.
_ENV_INPUT_OVERRIDES: dict[str, float] = {}
_ENV_OUTPUT_OVERRIDES: dict[str, float] = {}


def _build_cost_table() -> dict[str, tuple[float, float]]:
    global _ENV_INPUT_OVERRIDES, _ENV_OUTPUT_OVERRIDES
    table = dict(_DEFAULT_COST_TABLE)
    _ENV_INPUT_OVERRIDES, _ENV_OUTPUT_OVERRIDES = _parse_env_cost_maps()
    table.update(_load_env_overrides())
    return table


_COST_TABLE: dict[str, tuple[float, float]] = _build_cost_table()

# Cache-read discount fraction per model-id prefix (multiplied against the input rate).
# Anthropic: most Claude models bill cache reads at 10 % of the input rate.
#   Exceptions (per platform.claude.com/docs/en/about-claude/pricing, 2026-09-30):
#     Fable 5.1 / Mythos 5.1 — 2.5 % ($0.25/MTok on a $10/MTok input rate).
#     Opus 5.5              — 5 %   ($0.20/MTok on a $4/MTok input rate).
#     Sonnet 5.5            — 5 %   ($0.10/MTok on a $2/MTok input rate;
#       checked against the pricing page 2026-11-01 — it was 10 % on 2026-09-30).
# Google Gemini: cached content billed at 25 % of the input rate (ai.google.dev/gemini-api/docs/caching).
# DeepSeek API: cache hit at 1/50th of the input rate (api-docs.deepseek.com/quick_start/pricing).
# Groq: implicit caching (automatic, 5-min TTL) discounts repeat inputs 50 %
#   (console.groq.com/docs/prompt-caching, 2026-07).  Applies to qwen/ and
#   meta-llama/ ids (the free openai/gpt-oss-* ids cost $0, fraction is moot).
# Per-model overrides must appear before the generic "claude-" prefix below.
_CACHE_READ_FRACTIONS: tuple[tuple[str, float], ...] = (
    # Per-model Anthropic overrides (more-specific prefixes before "claude-").
    ("claude-fable-5-1", 0.025),   # Fable 5.1 — 2.5 % of input rate
    ("claude-fable-5-2", 0.025),   # Fable 5.2 — 2.5 % of input rate ($0.20/MTok on $8/MTok base)
    ("claude-mythos-5-1", 0.025),  # Mythos 5.1 — same gated tier as Fable 5.1
    ("claude-mythos-5-2", 0.025),  # Mythos 5.2 — same gated tier as Fable 5.2
    ("claude-opus-5-5", 0.05),     # Opus 5.5  — 5 % of input rate
    ("claude-sonnet-5-5", 0.05),   # Sonnet 5.5 — 5 % of input rate
    # Gemini 4 Argon: cache reads at $0.10/MTok = 5 % of $2.00/MTok input rate.
    # Must appear before the generic "gemini-" 25 % fallback.
    # Source: computingforgeeks.com/gemini-4-argon-released-features-benchmarks/, 2026-10-25.
    ("gemini-4-argon", 0.05),
    ("google/gemini-4-argon", 0.05),
    # Gemini 4 Neon: cache reads at $0.15/MTok = 5 % of $3.00/MTok input rate.
    # Must appear before the generic "gemini-" 25 % fallback.
    # Source: openrouter.ai/google/gemini-4-neon, 2026-11-28.
    ("gemini-4-neon", 0.05),
    ("gemini4-neon", 0.05),  # catalogue alias
    ("google/gemini-4-neon", 0.05),
    # Gemini 4 Hydrogen: cache reads at $0.075/MTok = 5 % of $1.50/MTok input rate.
    # Must appear before the generic "gemini-" 25 % fallback.
    # Source: openrouter.ai/google/gemini-4-hydrogen, 2026-11-28.
    ("gemini-4-hydrogen", 0.05),
    ("gemini4-hydrogen", 0.05),  # catalogue alias
    ("google/gemini-4-hydrogen", 0.05),
    # Generic fallbacks.
    ("claude-", 0.10),
    ("gemini-", 0.25),
    ("deepseek-chat", 0.02),
    ("deepseek-reasoner", 0.02),
    ("deepseek-flash", 0.02),
    # Groq: qwen/ and meta-llama/ are paid models with 50 % implicit cache discount.
    ("qwen/", 0.50),
    ("meta-llama/", 0.50),
    # Mistral Large 4: cache reads at $0.14/MTok ≈ 10 % of $1.36/MTok input rate.
    # Source: mistral.ai pricing page capture 2026-10-22; gradually.ai/en/ai-models/
    # mistral-large-4, 2026-11-06.
    ("mistral-large-4-0", 0.10),
    # OpenAI GPT-6.1 Sol: cache reads at $0.10/MTok = 5 % of $2.00/MTok input rate.
    # Source: openrouter.ai/openai/gpt-6.1-sol, 2026-10-10.
    ("gpt-6.1-sol", 0.05),
    ("openai/gpt-6.1-sol", 0.05),
    # OpenAI GPT-6.1 Terra: cache reads at $0.05/MTok = 5 % of $1.00/MTok input rate.
    # Source: openrouter.ai/openai/gpt-6.1-terra, 2026-10-30.
    ("gpt-6.1-terra", 0.05),
    ("openai/gpt-6.1-terra", 0.05),
    # OpenAI GPT-6.2 Astra: cache reads at $0.40/MTok = 5 % of $8.00/MTok input rate.
    # Source: openrouter.ai/openai/gpt-6.2-astra, 2026-11-28.
    ("gpt-6.2-astra", 0.05),
    ("gpt6.2-astra", 0.05),  # catalogue alias
    ("openai/gpt-6.2-astra", 0.05),
    # OpenAI GPT-6.2 Sol: cache reads at $0.10/MTok = 5 % of $2.00/MTok input rate.
    # Source: openrouter.ai/openai/gpt-6.2-sol, 2026-11-28.
    ("gpt-6.2-sol", 0.05),
    ("gpt6.2-sol", 0.05),  # catalogue alias
    ("openai/gpt-6.2-sol", 0.05),
    # Inception Mercury 3: cached input ~90 % cheaper → $0.01/MTok = 10 % of $0.10/MTok.
    # Source: mindstudio.ai/blog/mercury-3-pricing-api, 2026-10-30.
    ("inception/mercury-3", 0.10),
    # Meta Muse Wonder: cached input $0.20/MTok = 5 % of $4.00/MTok input rate.
    # Source: openrouter.ai/meta/muse-wonder, 2026-10-24.
    ("muse-wonder-1.0", 0.05),
    ("meta/muse-wonder", 0.05),
    # Tencent Hy4: cached input ~$0.042/MTok ≈ 5 % of $0.83/MTok input rate.
    # Source: llmreference.com/model/hy4-preview/openrouter, 2026-11-07.
    ("tencent/hy4-preview", 0.05),
    # Gemini Omni 1.2 Flash (OpenRouter ID): same 25 % Gemini cache rate as the
    # bare "gemini-" prefix, but the OpenRouter "google/" prefix doesn't match it.
    ("google/gemini-omni-1.2-flash", 0.25),
)


def _cache_read_fraction(model: str) -> float:
    """Return the cache-read cost fraction for *model* (1.0 = no discount known)."""
    ml = model.lower()
    for prefix, frac in _CACHE_READ_FRACTIONS:
        if ml.startswith(prefix):
            return frac
    return 1.0


# Prompt-size pricing tiers, keyed by exact cost-table id: a call whose prompt
# exceeds ``threshold`` tokens is billed at the long-context input/output rates.
_LONG_CONTEXT_TIERS: dict[str, tuple[int, float, float]] = {
    # GPT-6.1 Terra: $2.00/$7.50 per MTok above 272K input tokens (see table).
    "gpt-6.1-terra": (272_000, 2.0, 7.5),
    "openai/gpt-6.1-terra": (272_000, 2.0, 7.5),
    # GPT-6.2 Astra: long-context tier (>272K): $16.00/$60.00 per MTok.
    "gpt-6.2-astra": (272_000, 16.0, 60.0),
    "gpt6.2-astra": (272_000, 16.0, 60.0),  # catalogue alias
    "openai/gpt-6.2-astra": (272_000, 16.0, 60.0),
    # GPT-6.2 Sol: long-context tier (>272K): $4.00/$15.00 per MTok.
    "gpt-6.2-sol": (272_000, 4.0, 15.0),
    "gpt6.2-sol": (272_000, 4.0, 15.0),  # catalogue alias
    "openai/gpt-6.2-sol": (272_000, 4.0, 15.0),
}


def cost_for_tokens(
    model: str, prompt_tokens: int, completion_tokens: int, cached_tokens: int = 0,
    cache_write_extra: float = 0.0,
) -> float:
    """Return the USD cost for (prompt_tokens, completion_tokens) on *model*.

    ``cached_tokens`` are a subset of ``prompt_tokens`` that the provider served
    from its prompt cache.  Supported providers bill cache reads at a fraction of
    the standard input rate (see ``_CACHE_READ_FRACTIONS``); unsupported providers
    treat cached tokens as ordinary input tokens (fraction = 1.0).
    ``cache_write_extra`` adds input-rate token equivalents (``cache_write_surcharge_tokens``).

    Returns 0.0 for unknown / free-tier models.
    """
    costs = _COST_TABLE.get(model)
    if costs is None:
        # Fuzzy fallback: check if any key is a prefix / suffix match
        model_lower = model.lower()
        for key, val in _COST_TABLE.items():
            if key.lower() in model_lower or model_lower in key.lower():
                costs = val
                break
    if costs is None:
        return 0.0
    input_per_m, output_per_m = costs
    tier = _LONG_CONTEXT_TIERS.get(model)
    if tier is not None and prompt_tokens > tier[0]:
        input_per_m = _ENV_INPUT_OVERRIDES.get(model, tier[1])
        output_per_m = _ENV_OUTPUT_OVERRIDES.get(model, tier[2])
    # Price cached and non-cached input tokens separately.
    cached = max(0, min(cached_tokens, prompt_tokens))
    non_cached = prompt_tokens - cached
    frac = _cache_read_fraction(model)
    return (
        non_cached * input_per_m
        + cached * input_per_m * frac
        + cache_write_extra * input_per_m
        + completion_tokens * output_per_m
    ) / 1_000_000.0


# ── Aggregate store ───────────────────────────────────────────────────────────
# Dict[model_id, Dict[field, value]]; no locking (best-effort counters).


def _new_model_entry() -> dict[str, Any]:
    return {
        "calls": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "estimated_cost_usd": 0.0,
        "providers": set(),
    }


def _new_tag_entry() -> dict[str, Any]:
    return {"calls": 0, "total_tokens": 0, "estimated_cost_usd": 0.0}


_stats: dict[str, dict[str, Any]] = defaultdict(_new_model_entry)
# Per-task-category breakdown (e.g. "code_generation", "reasoning",
# "fast_response" — see router/classifier.py). Populated only for callers
# that pass ``tag``; existing untagged calls roll up under "untagged" so
# totals still reconcile against get_stats()["totals"].
_tag_stats: dict[str, dict[str, Any]] = defaultdict(_new_tag_entry)
_total_calls: int = 0
_total_cost_usd: float = 0.0
# Per attribution label (project / billing group): each label keeps its own
# models / by_tag / totals so ``get_stats(label=...)`` answers in the same shape.
# Stays empty until a labelled call lands, so an unlabelled deployment's
# snapshot is unchanged byte for byte.
_label_stats: dict[str, dict[str, Any]] = {}


def _accumulate(models: dict, tags: dict, model: str, provider_id: str,
                prompt_tokens: int, completion_tokens: int, tag: str, cost: float) -> None:
    entry = models[model]
    entry["calls"] += 1
    entry["prompt_tokens"] += prompt_tokens
    entry["completion_tokens"] += completion_tokens
    entry["total_tokens"] += prompt_tokens + completion_tokens
    entry["estimated_cost_usd"] += cost
    if provider_id:
        entry["providers"].add(provider_id)
    tag_entry = tags[tag or "untagged"]
    tag_entry["calls"] += 1
    tag_entry["total_tokens"] += prompt_tokens + completion_tokens
    tag_entry["estimated_cost_usd"] += cost


def _label_view(label: str) -> dict[str, Any]:
    view = _label_stats.get(label)
    if view is None:
        view = {"models": defaultdict(_new_model_entry), "by_tag": defaultdict(_new_tag_entry),
                "calls": 0, "cost": 0.0}
        _label_stats[label] = view
    return view


def record_usage(
    model: str,
    *,
    provider_id: str = "",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cached_tokens: int = 0,
    tag: str = "untagged",
    label: str | None = None,
    cache_write_extra: float = 0.0,
    latency_ms: int = 0,
    persist: bool = True,
) -> None:
    """Record token usage for *model* (fire-and-forget, never raises).

    ``tag`` is a coarse task-category label (see router/classifier.py's
    ``classify_task()``) used to break down spend by kind of work, not just
    by model — callers that don't have a category default to "untagged".
    ``cached_tokens`` is the subset of ``prompt_tokens`` served from cache;
    see ``cost_for_tokens`` for how providers discount them.
    ``label`` is an optional project / billing-group label; ``None`` falls back
    to the ``COST_ATTRIBUTION_LABEL`` control, read at call time.
    ``persist=False`` keeps the call out of the stored usage ledger, for a path
    that writes its own row.
    """
    global _total_calls, _total_cost_usd
    try:
        from packages.config.cost_settings import resolve_cost_label

        cost = cost_for_tokens(model, prompt_tokens, completion_tokens, cached_tokens, cache_write_extra)
        _accumulate(_stats, _tag_stats, model, provider_id,
                    prompt_tokens, completion_tokens, tag, cost)
        _total_calls += 1
        _total_cost_usd += cost
        resolved = resolve_cost_label(label)
        if resolved:
            view = _label_view(resolved)
            _accumulate(view["models"], view["by_tag"], model, provider_id,
                        prompt_tokens, completion_tokens, tag, cost)
            view["calls"] += 1
            view["cost"] += cost
        if persist:
            from packages.ai import usage_ledger

            usage_ledger.record(model, prompt_tokens, completion_tokens, provider_id=provider_id,
                                latency_ms=latency_ms, spend_usd=cost, tag=tag)
    except Exception as exc:
        log.debug("cost_tracker.record_usage error (ignored): %s", exc)


def record_anthropic_usage(
    model: str, provider_id: str, reply: Any, *, latency_ms: int = 0,
) -> tuple[int, int]:
    """Record a native Anthropic reply (SDK object or JSON body); returns its token counts."""
    usage = reply.get("usage") if isinstance(reply, dict) else getattr(reply, "usage", None)
    if not isinstance(usage, dict):
        dump = getattr(usage, "model_dump", None)
        usage = dump() if callable(dump) else {
            k: getattr(usage, k, 0) for k in ("input_tokens", "output_tokens")}
    usage = usage if isinstance(usage, dict) else {}
    prompt, cached = anthropic_prompt_tokens(usage), cached_prompt_tokens(usage)
    completion = _usage_int(usage.get("output_tokens"))
    record_usage(model, provider_id=provider_id, prompt_tokens=prompt, completion_tokens=completion,
                 cached_tokens=cached, cache_write_extra=cache_write_surcharge_tokens(usage),
                 latency_ms=latency_ms)
    return prompt, completion


def _snapshot(models: dict, tags: dict, calls: int, cost: float) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for model, entry in models.items():
        result[model] = {
            "calls": entry["calls"],
            "prompt_tokens": entry["prompt_tokens"],
            "completion_tokens": entry["completion_tokens"],
            "total_tokens": entry["total_tokens"],
            "estimated_cost_usd": round(entry["estimated_cost_usd"], 6),
            "providers": sorted(entry["providers"]),
        }
    by_tag = {
        tag: {
            "calls": entry["calls"],
            "total_tokens": entry["total_tokens"],
            "estimated_cost_usd": round(entry["estimated_cost_usd"], 6),
        }
        for tag, entry in tags.items()
    }
    return {
        "models": result,
        "by_tag": by_tag,
        "totals": {"calls": calls, "estimated_cost_usd": round(cost, 6)},
    }


def get_stats(label: str | None = None) -> dict[str, Any]:
    """Return a JSON-serialisable snapshot of per-model cost attribution.

    With *label*, the snapshot covers only the calls recorded under that
    attribution label (same shape, plus ``"label"``). Without it, a ``by_label``
    rollup is added once any labelled call exists.
    """
    if label:
        from packages.config.cost_settings import normalize_cost_label

        label = normalize_cost_label(label) or label
        view = _label_stats.get(label) or {"models": {}, "by_tag": {}, "calls": 0, "cost": 0.0}
        snap = _snapshot(view["models"], view["by_tag"], view["calls"], view["cost"])
        return {**snap, "label": label}
    snap = _snapshot(_stats, _tag_stats, _total_calls, _total_cost_usd)
    if _label_stats:
        snap["by_label"] = {
            name: {
                "calls": view["calls"],
                "total_tokens": sum(e["total_tokens"] for e in view["models"].values()),
                "estimated_cost_usd": round(view["cost"], 6),
            }
            for name, view in _label_stats.items()
        }
    return snap


def clear_stats() -> None:
    """Reset all aggregates (intended for testing)."""
    global _total_calls, _total_cost_usd
    _stats.clear()
    _tag_stats.clear()
    _label_stats.clear()
    _total_calls = 0
    _total_cost_usd = 0.0


def get_cost_table() -> dict[str, dict[str, float]]:
    """Return the active cost table as a JSON-serialisable dict."""
    return {
        model: {"input_per_million_usd": inp, "output_per_million_usd": out}
        for model, (inp, out) in _COST_TABLE.items()
    }
