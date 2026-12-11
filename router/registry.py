"""Model capability registry.

Defines the known local models, their strengths, and context limits.
The router uses this to select the best model for a task category.

Extend via ROUTER_EXTRA_MODELS env var (see .env.example) without touching code.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass
class ModelCapability:
    name: str
    strengths: list[str]
    context_window: int
    type: str  # "coder" | "reasoning" | "general"
    cost_tier: int  # 1=lightest, 2=medium, 3=heaviest (relative resource use)
    tags: list[str] = field(default_factory=list)
    vision: bool = False  # True if model accepts image_url content parts


# ── Built-in registry ──────────────────────────────────────────────────────────
# Keyed by the Ollama model name (same value you pass to /v1/chat/completions).

_DEFAULT_REGISTRY: dict[str, ModelCapability] = {
    "qwen3-coder:30b": ModelCapability(
        name="qwen3-coder:30b",
        strengths=[
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "data_analysis",
            "conversation",
        ],
        context_window=32768,
        type="coder",
        cost_tier=2,
    ),
    "deepseek-r1:32b": ModelCapability(
        name="deepseek-r1:32b",
        strengths=[
            "reasoning",
            "analysis",
            "planning",
            "math",
            "complex_tasks",
            "data_analysis",
        ],
        context_window=32768,
        type="reasoning",
        cost_tier=3,
    ),
    "deepseek-r1:32b-16k": ModelCapability(
        name="deepseek-r1:32b-16k",
        strengths=[
            "reasoning",
            "analysis",
            "planning",
            "math",
            "complex_tasks",
            "data_analysis",
        ],
        context_window=16384,
        type="reasoning",
        cost_tier=3,
    ),
    "deepseek-r1:671b": ModelCapability(
        name="deepseek-r1:671b",
        strengths=[
            "reasoning",
            "analysis",
            "planning",
            "math",
            "complex_tasks",
            "data_analysis",
        ],
        context_window=131072,
        type="reasoning",
        cost_tier=3,
        tags=["flagship"],
    ),
    "qwen3-coder:7b": ModelCapability(
        name="qwen3-coder:7b",
        # Preferred for fast_response — smallest registered coder model
        strengths=[
            "code_generation",
            "code_debugging",
            "tool_use",
            "fast_response",
            "conversation",
        ],
        context_window=32768,
        type="coder",
        cost_tier=1,
        tags=["lightweight"],
    ),
    # ── Gemma 4 (Google, April 2026) ─────────────────────────────────────────
    # Interleaved-attention architecture; strong multimodal + code + tool-use.
    "gemma4:27b": ModelCapability(
        name="gemma4:27b",
        strengths=[
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "reasoning",
            "analysis",
            "long_context",
            "conversation",
        ],
        context_window=128000,
        type="general",
        cost_tier=2,
        tags=["multimodal", "google", "gemma4"],
        vision=True,
    ),
    "gemma4:9b": ModelCapability(
        name="gemma4:9b",
        strengths=[
            "code_generation",
            "code_debugging",
            "tool_use",
            "conversation",
            "fast_response",
        ],
        context_window=128000,
        type="general",
        cost_tier=1,
        tags=["multimodal", "google", "gemma4", "lightweight"],
        vision=True,
    ),
    "gemma4:2b": ModelCapability(
        name="gemma4:2b",
        strengths=["conversation", "fast_response"],
        context_window=32768,
        type="general",
        cost_tier=1,
        tags=["google", "gemma4", "ultra-fast"],
    ),
    # ── Qwen3-Coder 235B (Qwen3 family, 2025) ────────────────────────────────
    # Flagship Qwen3-Coder variant; MoE architecture; best-in-class for code.
    "qwen3-coder:235b": ModelCapability(
        name="qwen3-coder:235b",
        strengths=[
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "reasoning",
            "data_analysis",
            "complex_tasks",
        ],
        context_window=131072,
        type="coder",
        cost_tier=3,
        tags=["qwen3", "flagship", "moe"],
    ),
    # ── Llama 4 (Meta, April 2025) ───────────────────────────────────────────
    # Scout: 17Bx16E MoE, 10M context; Maverick: 17Bx128E, 1M context.
    "llama4-maverick:17b": ModelCapability(
        name="llama4-maverick:17b",
        strengths=[
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "reasoning",
            "analysis",
            "long_context",
            "conversation",
            "data_analysis",
        ],
        context_window=1048576,
        type="general",
        cost_tier=2,
        tags=["llama4", "meta", "moe", "multimodal"],
        vision=True,
    ),
    "llama4-scout:17b": ModelCapability(
        name="llama4-scout:17b",
        strengths=[
            "code_generation",
            "code_debugging",
            "tool_use",
            "conversation",
            "fast_response",
            "data_analysis",
        ],
        context_window=10485760,
        type="general",
        cost_tier=1,
        tags=["llama4", "meta", "moe", "multimodal", "lightweight"],
        vision=True,
    ),
    # ── DeepSeek V4 (June 2026) ────────────────────────────────────────────────
    # V4 Pro: 1.6T MoE (49B active), 1M context. Replaces V3 as flagship.
    # API names deepseek-chat/deepseek-reasoner deprecated July 24 2026.
    "deepseek-v4-0324": ModelCapability(
        name="deepseek-v4-0324",
        strengths=[
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "reasoning",
            "analysis",
            "planning",
            "long_context",
            "data_analysis",
            "conversation",
            "complex_tasks",
        ],
        context_window=131072,
        type="coder",
        cost_tier=3,
        tags=["deepseek", "moe", "flagship", "v4"],
    ),
    # ── DeepSeek V3 (Dec 2024) ────────────────────────────────────────────────
    # 685B MoE model; strong code + reasoning; lower cost than R1.
    "deepseek-v3:685b": ModelCapability(
        name="deepseek-v3:685b",
        strengths=[
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "reasoning",
            "analysis",
            "planning",
            "long_context",
            "data_analysis",
            "conversation",
        ],
        context_window=131072,
        type="coder",
        cost_tier=2,
        tags=["deepseek", "moe", "flagship"],
    ),
    # ── Claude aliases ────────────────────────────────────────────────────────
    "claude-3-5-sonnet-20241022": ModelCapability(
        name="claude-3-5-sonnet-20241022",
        strengths=[
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
        ],
        context_window=32768,
        type="coder",
        cost_tier=2,
        tags=["alias"],
    ),
    "claude-3-opus-20240229": ModelCapability(
        name="claude-3-opus-20240229",
        strengths=["reasoning", "analysis", "planning", "math", "complex_tasks"],
        context_window=32768,
        type="reasoning",
        cost_tier=3,
        tags=["alias"],
    ),
    # ── Qwen 3.6 (June 2026) ────────────────────────────────────────────────
    # 27B dense: 77.2% SWE-bench, fits 24GB VRAM at Q4. Best local coder.
    "qwen3.6:27b": ModelCapability(
        name="qwen3.6:27b",
        strengths=[
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "reasoning",
            "analysis",
            "long_context",
            "data_analysis",
            "conversation",
        ],
        context_window=128000,
        type="coder",
        cost_tier=2,
        tags=["qwen3.6", "dense", "swe-bench-top"],
    ),
    # 35B MoE (35B-A3B): efficient variant, 13GB at IQ3.
    "qwen3.6:35b": ModelCapability(
        name="qwen3.6:35b",
        strengths=[
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "reasoning",
            "analysis",
            "long_context",
            "conversation",
            "multimodal",
        ],
        context_window=128000,
        type="general",
        cost_tier=2,
        tags=["qwen3.6", "moe", "multimodal"],
        vision=True,
    ),
    # ── Installed local models ────────────────────────────────────────────────
    "gemma4:latest": ModelCapability(
        name="gemma4:latest",
        strengths=[
            "general",
            "conversation",
            "code_generation",
            "analysis",
            "reasoning",
            "multimodal",
        ],
        context_window=8192,
        type="general",
        cost_tier=1,
        tags=["google", "gemma4", "lightweight", "installed"],
        vision=True,
    ),
    "tinyllama:latest": ModelCapability(
        name="tinyllama:latest",
        strengths=["general", "conversation", "fast_response"],
        context_window=2048,
        type="general",
        cost_tier=1,
        tags=["lightweight", "fast", "installed"],
    ),
    # ── Anthropic API — Claude 4 family (direct API) ───────────────────────────
    # Opus 4.8: latest Opus; adds effort parameter + faster output.
    "claude-opus-4-8": ModelCapability(
        name="claude-opus-4-8",
        strengths=[
            "reasoning",
            "analysis",
            "planning",
            "complex_tasks",
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "data_analysis",
            "math",
        ],
        context_window=200000,
        type="reasoning",
        cost_tier=3,
        tags=["anthropic", "claude", "claude4", "flagship"],
    ),
    # Sonnet 4.6: best balance of speed and capability in Claude 4 family.
    "claude-sonnet-4-6": ModelCapability(
        name="claude-sonnet-4-6",
        strengths=[
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "analysis",
            "data_analysis",
        ],
        context_window=200000,
        type="coder",
        cost_tier=2,
        tags=["anthropic", "claude", "claude4"],
    ),
    # ── AWS Bedrock — Claude 4 family ─────────────────────────────────────────
    # Opus 4.8: latest, requires Bedrock cross-region inference profile
    "us.anthropic.claude-opus-4-8": ModelCapability(
        name="us.anthropic.claude-opus-4-8",
        strengths=[
            "reasoning",
            "analysis",
            "planning",
            "complex_tasks",
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "data_analysis",
            "math",
        ],
        context_window=200000,
        type="reasoning",
        cost_tier=3,
        tags=["bedrock", "claude", "flagship", "claude4"],
    ),
    # Opus 4.7: requires AWS Sales approval; listed for when access is granted
    "us.anthropic.claude-opus-4-7": ModelCapability(
        name="us.anthropic.claude-opus-4-7",
        strengths=[
            "reasoning",
            "analysis",
            "planning",
            "complex_tasks",
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "data_analysis",
        ],
        context_window=200000,
        type="reasoning",
        cost_tier=3,
        tags=["bedrock", "claude", "flagship", "claude4"],
    ),
    # Opus 4.6: highest available Opus on Bedrock (confirmed accessible)
    "us.anthropic.claude-opus-4-6-v1": ModelCapability(
        name="us.anthropic.claude-opus-4-6-v1",
        strengths=[
            "reasoning",
            "analysis",
            "planning",
            "complex_tasks",
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "data_analysis",
        ],
        context_window=200000,
        type="reasoning",
        cost_tier=3,
        tags=["bedrock", "claude", "flagship", "claude4"],
    ),
    "us.anthropic.claude-sonnet-4-6": ModelCapability(
        name="us.anthropic.claude-sonnet-4-6",
        strengths=[
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "analysis",
            "data_analysis",
        ],
        context_window=200000,
        type="coder",
        cost_tier=2,
        tags=["bedrock", "claude", "claude4"],
    ),
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": ModelCapability(
        name="us.anthropic.claude-haiku-4-5-20251001-v1:0",
        strengths=["fast_response", "conversation", "code_generation", "tool_use"],
        context_window=200000,
        type="coder",
        cost_tier=1,
        tags=["bedrock", "claude", "claude4", "fast"],
    ),
    # ── Anthropic API — Claude 5 standard family ──────────────────────────────
    # Opus 5: flagship most-capable model, GA August 2026. Replaces Opus 4.x as
    # the highest-quality option for planning, reasoning, and complex tasks.
    "claude-opus-5": ModelCapability(
        name="claude-opus-5",
        strengths=[
            "reasoning",
            "analysis",
            "planning",
            "math",
            "complex_tasks",
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "data_analysis",
        ],
        context_window=1048576,
        type="reasoning",
        cost_tier=3,
        tags=["anthropic", "claude", "claude5", "flagship"],
    ),
    # Sonnet 5: best balance of intelligence and speed, GA July 2026.
    # 1M-token context window with adaptive thinking (extended reasoning on demand).
    "claude-sonnet-5": ModelCapability(
        name="claude-sonnet-5",
        strengths=[
            "reasoning",
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "analysis",
            "data_analysis",
            "complex_tasks",
        ],
        context_window=1048576,
        type="reasoning",
        cost_tier=2,
        tags=["anthropic", "claude", "claude5", "long_context", "adaptive_thinking"],
    ),
    # Dated alias pinned to the May 2026 checkpoint.
    "claude-sonnet-5-20260501": ModelCapability(
        name="claude-sonnet-5-20260501",
        strengths=[
            "reasoning",
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "analysis",
            "data_analysis",
            "complex_tasks",
        ],
        context_window=1048576,
        type="reasoning",
        cost_tier=2,
        tags=["anthropic", "claude", "claude5", "long_context", "adaptive_thinking", "pinned"],
    ),
    # ── Anthropic API — Claude 5.5 family (September–October 2026) ───────────
    # Sonnet 5.5: best balance of intelligence/speed; $2/$10 per MTok; 1M context.
    # Released 2026-09-29; replaces Sonnet 5 for most use cases.
    "claude-sonnet-5-5": ModelCapability(
        name="claude-sonnet-5-5",
        strengths=[
            "reasoning",
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "analysis",
            "data_analysis",
            "complex_tasks",
        ],
        context_window=1048576,
        type="reasoning",
        cost_tier=2,
        tags=["anthropic", "claude", "claude5", "long_context", "adaptive_thinking"],
    ),
    "claude-sonnet-5-5-20260929": ModelCapability(
        name="claude-sonnet-5-5-20260929",
        strengths=[
            "reasoning",
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "analysis",
            "data_analysis",
            "complex_tasks",
        ],
        context_window=1048576,
        type="reasoning",
        cost_tier=2,
        tags=["anthropic", "claude", "claude5", "long_context", "adaptive_thinking", "pinned"],
    ),
    # Opus 5.5: 40 % faster and 20 % cheaper than Opus 5; $4/$20 per MTok; 1M context.
    # Released 2026-09-22.
    "claude-opus-5-5": ModelCapability(
        name="claude-opus-5-5",
        strengths=[
            "reasoning",
            "analysis",
            "planning",
            "math",
            "complex_tasks",
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "data_analysis",
        ],
        context_window=1048576,
        type="reasoning",
        cost_tier=3,
        tags=["anthropic", "claude", "claude5", "flagship", "long_context"],
    ),
    "claude-opus-5-5-20260922": ModelCapability(
        name="claude-opus-5-5-20260922",
        strengths=[
            "reasoning",
            "analysis",
            "planning",
            "math",
            "complex_tasks",
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "data_analysis",
        ],
        context_window=1048576,
        type="reasoning",
        cost_tier=3,
        tags=["anthropic", "claude", "claude5", "flagship", "long_context", "pinned"],
    ),
    # Haiku 5.5: fastest and cheapest Claude 5-gen model; $0.10/$0.50 per MTok; 1M context.
    # Released 2026-10-07.
    "claude-haiku-5-5": ModelCapability(
        name="claude-haiku-5-5",
        strengths=["fast_response", "conversation", "code_generation", "tool_use"],
        context_window=1048576,
        type="coder",
        cost_tier=1,
        tags=["anthropic", "claude", "claude5", "fast", "long_context"],
    ),
    "claude-haiku-5-5-20261007": ModelCapability(
        name="claude-haiku-5-5-20261007",
        strengths=["fast_response", "conversation", "code_generation", "tool_use"],
        context_window=1048576,
        type="coder",
        cost_tier=1,
        tags=["anthropic", "claude", "claude5", "fast", "long_context", "pinned"],
    ),
    # ── Anthropic API — Claude Haiku 4.5 (fast/compact) ───────────────────────
    # Referenced in packages/ai/brain_config.py presets and the cost tracker,
    # and already routed via _build_builtin_model_map, but had no capability
    # profile here — meaning the router couldn't do capability-based selection
    # or fallback for it.
    "claude-haiku-4-5": ModelCapability(
        name="claude-haiku-4-5",
        strengths=["fast_response", "conversation", "code_generation", "tool_use"],
        context_window=200000,
        type="coder",
        cost_tier=1,
        tags=["anthropic", "claude", "claude4", "fast"],
    ),
    # Dated alias pinned to the October 2025 checkpoint.
    "claude-haiku-4-5-20251001": ModelCapability(
        name="claude-haiku-4-5-20251001",
        strengths=["fast_response", "conversation", "code_generation", "tool_use"],
        context_window=200000,
        type="coder",
        cost_tier=1,
        tags=["anthropic", "claude", "claude4", "fast", "pinned"],
    ),
    # ── Anthropic API — Claude 5 family (Mythos-class tier, above Opus) ──────
    # Fable 5.2: successor to Fable 5.1; $8/$40 per MTok; 1M context.
    # Released 2026-11-16. Same export-control gate as Fable 5 — requires
    # ROUTER_ALLOW_FABLE5=1; see get_registry() for the runtime pop.
    "claude-fable-5-2": ModelCapability(
        name="claude-fable-5-2",
        strengths=[
            "reasoning",
            "analysis",
            "planning",
            "math",
            "complex_tasks",
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "data_analysis",
        ],
        context_window=1048576,
        type="reasoning",
        cost_tier=3,
        tags=["anthropic", "claude", "claude5", "flagship", "mythos-class", "suspended"],
    ),
    # Fable 5: most intelligent generally available model; standard safeguards.
    # NOTE: suspended under US export-control directive as of 2026-06-12.
    # Gated behind ROUTER_ALLOW_FABLE5=1 so it stays out of default routing.
    "claude-fable-5": ModelCapability(
        name="claude-fable-5",
        strengths=[
            "reasoning",
            "analysis",
            "planning",
            "math",
            "complex_tasks",
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "data_analysis",
        ],
        context_window=200000,
        type="reasoning",
        cost_tier=3,
        tags=["anthropic", "claude", "claude5", "flagship", "mythos-class", "suspended"],
    ),
    # Mythos 5: same underlying model as Fable 5, fewer dual-use safeguards;
    # ONLY available to Anthropic-approved organizations. Gated behind
    # ROUTER_ALLOW_MYTHOS=1 so it never enters routing by default.
    "claude-mythos-5": ModelCapability(
        name="claude-mythos-5",
        strengths=[
            "reasoning",
            "analysis",
            "planning",
            "math",
            "complex_tasks",
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "conversation",
            "data_analysis",
        ],
        context_window=200000,
        type="reasoning",
        cost_tier=3,
        tags=["anthropic", "claude", "claude5", "flagship", "mythos-class", "restricted", "approved-orgs-only"],
    ),
    # ── North Mini Code (Cohere Labs, June 2026) ─────────────────────────────
    # 30B / 3B-active sparse MoE agentic coding model (Apache-2.0). 256K context,
    # native tool-use + interleaved thinking, RLVR-trained on real SWE/terminal
    # tasks (SWE-bench Verified 67.6, Terminal-Bench 2.0 36.0). The agency's
    # default local coding brain — see config/models.yaml (ollama executor
    # preset) and packages/ai/brain_config.resolve_coding_model_preference.
    # cost_tier=2: a 3B-active MoE is genuinely light (~19 GB q4_K_M) yet
    # capable; registered here so the proxy can route/serve/health-check it
    # without displacing the existing heaviest-tier default coder.
    "north-mini-code-1.0": ModelCapability(
        name="north-mini-code-1.0",
        strengths=[
            "code_generation",
            "code_debugging",
            "code_review",
            "tool_use",
            "long_context",
            "complex_tasks",
            "data_analysis",
            "conversation",
        ],
        context_window=262144,
        type="coder",
        cost_tier=2,
        tags=["cohere", "north", "moe", "agentic", "swe-bench-top", "apache2"],
    ),
}


def get_registry() -> dict[str, ModelCapability]:
    """Return model registry, extended with ROUTER_EXTRA_MODELS env entries.

    ROUTER_EXTRA_MODELS format (comma-separated):
        model_name:type:strength1+strength2+strength3

    Example::
        ROUTER_EXTRA_MODELS=my-model:7b:coder:code_generation+tool_use,llama3:8b:general:conversation
    """
    registry = dict(_DEFAULT_REGISTRY)

    # claude-mythos-5 requires an Anthropic-approved organization; keep it
    # out of the default routing pool unless explicitly enabled.
    if os.environ.get("ROUTER_ALLOW_MYTHOS", "0").strip().lower() not in ("1", "true", "yes", "on"):
        registry.pop("claude-mythos-5", None)

    # claude-fable-5 is suspended under US export-control directive (2026-06-12);
    # keep out of routing unless the operator explicitly opts in.
    if os.environ.get("ROUTER_ALLOW_FABLE5", "0").strip().lower() not in ("1", "true", "yes", "on"):
        registry.pop("claude-fable-5", None)
        registry.pop("claude-fable-5-2", None)

    raw = os.environ.get("ROUTER_EXTRA_MODELS", "").strip()
    if raw:
        for entry in raw.split(","):
            parts = entry.strip().split(":", 2)
            if len(parts) == 3:
                name, mtype, strengths_raw = parts
                name = name.strip()
                mtype = mtype.strip()
                strengths = [
                    s.strip() for s in strengths_raw.strip().split("+") if s.strip()
                ]
                if name and strengths:
                    registry[name] = ModelCapability(
                        name=name,
                        strengths=strengths,
                        context_window=32768,
                        type=mtype,
                        cost_tier=2,
                    )

    # Hook MODEL_MAP so aliases appear in registry natively
    raw_map = os.environ.get("MODEL_MAP", "").strip()
    if raw_map:
        for pair in raw_map.split(","):
            pair = pair.strip()
            if ":" in pair:
                src, dst = pair.split(":", 1)
                src, dst = src.strip(), dst.strip()
                if src and dst and dst in registry:
                    registry[src] = ModelCapability(
                        name=src,
                        strengths=registry[dst].strengths,
                        context_window=registry[dst].context_window,
                        type=registry[dst].type,
                        cost_tier=registry[dst].cost_tier,
                        tags=["alias"],
                    )

    return registry


def best_model_for(
    category: str, registry: dict[str, ModelCapability] | None = None
) -> str:
    """Return the name of the best model for a given task category.

    Falls back to AGENT_EXECUTOR_MODEL env var, then 'qwen3-coder:30b'.
    """
    if registry is None:
        registry = get_registry()

    # Models that have the category in strengths, sorted by cost_tier desc
    # (prefer the most capable model within the category)
    candidates = [cap for cap in registry.values() if category in cap.strengths]
    if candidates:
        candidates.sort(key=lambda c: c.cost_tier, reverse=True)
        return candidates[0].name

    return os.environ.get("AGENT_EXECUTOR_MODEL", "meta/llama-3.3-70b-instruct")


def best_vision_model(registry: dict[str, ModelCapability] | None = None) -> str | None:
    """Return the name of the best registered vision-capable model, or None.

    Prefers explicit VISION_MODEL env var, then the highest cost_tier vision model.
    """
    explicit = os.environ.get("VISION_MODEL", "").strip()
    if explicit:
        return explicit
    if registry is None:
        registry = get_registry()
    candidates = [cap for cap in registry.values() if cap.vision]
    if not candidates:
        return None
    candidates.sort(key=lambda c: c.cost_tier, reverse=True)
    return candidates[0].name


def has_image_content(messages: list[dict] | None) -> bool:
    """Return True if any message contains an image_url content part."""
    if not messages:
        return False
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    return True
    return False
