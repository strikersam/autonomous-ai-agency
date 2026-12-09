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
    cached_prompt_tokens,
    usage_counts,
)

# Price tables extracted to price_tables.py (rule 28 — 800 line limit).
# Re-exported here so existing callers (tests etc.) continue to work unchanged.
from packages.ai.price_tables import (  # noqa: F401
    _CACHE_READ_FRACTIONS,
    _CACHE_WRITE_MULTIPLIERS,
    _DEFAULT_COST_TABLE,
    _LONG_CONTEXT_TIERS,
)

log = logging.getLogger("llm-cost-tracker")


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


def _cache_read_fraction(model: str) -> float:
    """Return the cache-read cost fraction for *model* (1.0 = no discount known)."""
    ml = model.lower()
    for prefix, frac in _CACHE_READ_FRACTIONS:
        if ml.startswith(prefix):
            return frac
    return 1.0


def _cache_write_multiplier(model: str) -> float:
    """Return the cache-write cost multiplier for *model* (1.0 = no premium).

    Anthropic charges 1.25× the input rate for 5-minute cache writes and 2.0×
    for 1-hour writes (``_CACHE_WRITE_MULTIPLIERS``).  Other providers do not
    charge a write premium, so this returns 1.0 for them.
    """
    ml = model.lower()
    for prefix, mult in _CACHE_WRITE_MULTIPLIERS:
        if ml.startswith(prefix):
            return mult
    return 1.0


def cost_for_tokens(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    """Return the USD cost for (prompt_tokens, completion_tokens) on *model*.

    ``cached_tokens`` are a subset of ``prompt_tokens`` that the provider served
    from its prompt cache.  Supported providers bill cache reads at a fraction of
    the standard input rate (see ``_CACHE_READ_FRACTIONS``); unsupported providers
    treat cached tokens as ordinary input tokens (fraction = 1.0).

    ``cache_write_tokens`` are tokens written *into* the cache on this call
    (``cache_creation_input_tokens`` in Anthropic's usage block).  Anthropic
    charges a write premium (1.25× for 5-min TTL, 2.0× for 1-hour TTL); this
    function defaults to the 5-min rate.  Pass 0 for providers that do not
    charge separately for writes.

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
    # Clamp and separate the three input buckets: plain, cache-write, cache-read.
    writes = max(0, min(cache_write_tokens, prompt_tokens))
    cached = max(0, min(cached_tokens, prompt_tokens - writes))
    plain = prompt_tokens - writes - cached
    read_frac = _cache_read_fraction(model)
    write_mult = _cache_write_multiplier(model)
    return (
        plain * input_per_m
        + writes * input_per_m * write_mult
        + cached * input_per_m * read_frac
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
        "cache_write_tokens": 0,
        "cached_tokens": 0,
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


def _accumulate(
    models: dict, tags: dict, model: str, provider_id: str,
    prompt_tokens: int, completion_tokens: int, tag: str, cost: float,
    cache_write_tokens: int = 0, cached_tokens: int = 0,
) -> None:
    entry = models[model]
    entry["calls"] += 1
    entry["prompt_tokens"] += prompt_tokens
    entry["completion_tokens"] += completion_tokens
    entry["total_tokens"] += prompt_tokens + completion_tokens
    entry["cache_write_tokens"] += cache_write_tokens
    entry["cached_tokens"] += cached_tokens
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
    cache_write_tokens: int = 0,
    tag: str = "untagged",
    label: str | None = None,
) -> None:
    """Record token usage for *model* (fire-and-forget, never raises).

    ``tag`` is a coarse task-category label (see router/classifier.py's
    ``classify_task()``) used to break down spend by kind of work, not just
    by model — callers that don't have a category default to "untagged".
    ``cached_tokens`` is the subset of ``prompt_tokens`` served from cache;
    see ``cost_for_tokens`` for how providers discount them.
    ``cache_write_tokens`` is the number of tokens written into the provider's
    cache on this call (``cache_creation_input_tokens`` in Anthropic's usage
    block).  Anthropic charges a write premium (1.25× for 5-min TTL); other
    providers pass 0.
    ``label`` is an optional project / billing-group label; ``None`` falls back
    to the ``COST_ATTRIBUTION_LABEL`` control, read at call time.
    """
    global _total_calls, _total_cost_usd
    try:
        from packages.config.cost_settings import resolve_cost_label

        cost = cost_for_tokens(
            model, prompt_tokens, completion_tokens, cached_tokens, cache_write_tokens
        )
        _accumulate(_stats, _tag_stats, model, provider_id,
                    prompt_tokens, completion_tokens, tag, cost,
                    cache_write_tokens, cached_tokens)
        _total_calls += 1
        _total_cost_usd += cost
        resolved = resolve_cost_label(label)
        if resolved:
            view = _label_view(resolved)
            _accumulate(view["models"], view["by_tag"], model, provider_id,
                        prompt_tokens, completion_tokens, tag, cost,
                        cache_write_tokens, cached_tokens)
            view["calls"] += 1
            view["cost"] += cost
    except Exception as exc:
        log.debug("cost_tracker.record_usage error (ignored): %s", exc)


def _snapshot(models: dict, tags: dict, calls: int, cost: float) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for model, entry in models.items():
        result[model] = {
            "calls": entry["calls"],
            "prompt_tokens": entry["prompt_tokens"],
            "completion_tokens": entry["completion_tokens"],
            "total_tokens": entry["total_tokens"],
            "cache_write_tokens": entry.get("cache_write_tokens", 0),
            "cached_tokens": entry.get("cached_tokens", 0),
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
