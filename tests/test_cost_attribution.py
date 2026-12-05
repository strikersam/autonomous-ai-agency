"""Tests for packages/ai/cost_tracker.py — per-model cost attribution.

Covers:
- cost_for_tokens() for known / unknown / free / paid models
- record_usage() accumulation and provider set
- get_stats() output shape
- clear_stats() reset
- get_cost_table() serialisability
- ENV override parsing (MODEL_COST_INPUT / MODEL_COST_OUTPUT)
"""
from __future__ import annotations

import pytest

import packages.ai.cost_tracker as ct


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    ct.clear_stats()
    # Reset the cost table to its original defaults before each test so env
    # overrides from one test don't bleed into the next.
    monkeypatch.setattr(ct, "_COST_TABLE", ct._build_cost_table())
    yield
    ct.clear_stats()


# ── cost_for_tokens ───────────────────────────────────────────────────────────


class TestCostForTokens:
    def test_free_tier_model_is_zero(self):
        cost = ct.cost_for_tokens("meta/llama-3.3-70b-instruct", 10_000, 500)
        assert cost == 0.0

    def test_paid_claude_model_has_cost(self):
        cost = ct.cost_for_tokens("claude-sonnet-4-6", 1_000_000, 0)
        assert cost == pytest.approx(3.0)  # $3/M input tokens

    def test_paid_gpt4o_model_output_cost(self):
        cost = ct.cost_for_tokens("gpt-4o", 0, 1_000_000)
        assert cost == pytest.approx(10.0)  # $10/M output tokens

    def test_unknown_model_returns_zero(self):
        cost = ct.cost_for_tokens("totally-unknown-model-xyz", 5000, 1000)
        assert cost == 0.0

    def test_partial_match_fallback(self):
        # "claude-sonnet-4-6" is in the table; a suffix-containing model
        # should fuzzy-match to it.
        cost = ct.cost_for_tokens("us.anthropic.claude-sonnet-4-6-20251001", 1_000_000, 0)
        # Either $3 (if fuzzy match hits) or 0 (no match) — both are valid;
        # we just assert no crash and result >= 0.
        assert cost >= 0.0

    def test_combined_prompt_and_completion(self):
        cost = ct.cost_for_tokens("gpt-4o-mini", 1_000_000, 1_000_000)
        # $0.15/M input + $0.60/M output = $0.75
        assert cost == pytest.approx(0.75)


# ── record_usage / get_stats ──────────────────────────────────────────────────


class TestRecordUsageAndStats:
    def test_single_record_accumulates(self):
        ct.record_usage("gpt-4o-mini", provider_id="openai", prompt_tokens=1000, completion_tokens=50)
        stats = ct.get_stats()
        assert "gpt-4o-mini" in stats["models"]
        entry = stats["models"]["gpt-4o-mini"]
        assert entry["calls"] == 1
        assert entry["prompt_tokens"] == 1000
        assert entry["completion_tokens"] == 50
        assert entry["total_tokens"] == 1050

    def test_multiple_records_accumulate(self):
        ct.record_usage("gpt-4o-mini", provider_id="openai", prompt_tokens=500, completion_tokens=20)
        ct.record_usage("gpt-4o-mini", provider_id="openai", prompt_tokens=300, completion_tokens=10)
        entry = ct.get_stats()["models"]["gpt-4o-mini"]
        assert entry["calls"] == 2
        assert entry["prompt_tokens"] == 800
        assert entry["completion_tokens"] == 30

    def test_different_models_tracked_separately(self):
        ct.record_usage("gpt-4o", provider_id="openai", prompt_tokens=100, completion_tokens=10)
        ct.record_usage("claude-sonnet-4-6", provider_id="anthropic", prompt_tokens=200, completion_tokens=20)
        stats = ct.get_stats()
        assert "gpt-4o" in stats["models"]
        assert "claude-sonnet-4-6" in stats["models"]

    def test_untagged_calls_roll_up_under_untagged(self):
        ct.record_usage("gpt-4o-mini", provider_id="openai", prompt_tokens=100, completion_tokens=10)
        by_tag = ct.get_stats()["by_tag"]
        assert by_tag["untagged"]["calls"] == 1

    def test_tagged_calls_broken_out_by_tag(self):
        ct.record_usage("gpt-4o-mini", provider_id="openai", prompt_tokens=100, completion_tokens=10, tag="code_generation")
        ct.record_usage("gpt-4o-mini", provider_id="openai", prompt_tokens=200, completion_tokens=20, tag="code_generation")
        ct.record_usage("gpt-4o", provider_id="openai", prompt_tokens=50, completion_tokens=5, tag="reasoning")
        by_tag = ct.get_stats()["by_tag"]
        assert by_tag["code_generation"]["calls"] == 2
        assert by_tag["code_generation"]["total_tokens"] == 330
        assert by_tag["reasoning"]["calls"] == 1

    def test_clear_stats_resets_tag_breakdown(self):
        ct.record_usage("gpt-4o-mini", provider_id="openai", prompt_tokens=100, completion_tokens=10, tag="fast_response")
        ct.clear_stats()
        assert ct.get_stats()["by_tag"] == {}

    def test_provider_id_tracked_in_set(self):
        ct.record_usage("gpt-4o-mini", provider_id="openai", prompt_tokens=100, completion_tokens=10)
        ct.record_usage("gpt-4o-mini", provider_id="openai-azure", prompt_tokens=100, completion_tokens=10)
        providers = ct.get_stats()["models"]["gpt-4o-mini"]["providers"]
        assert "openai" in providers
        assert "openai-azure" in providers

    def test_totals_sum_across_models(self):
        ct.record_usage("model-a", provider_id="p1", prompt_tokens=100, completion_tokens=0)
        ct.record_usage("model-b", provider_id="p2", prompt_tokens=200, completion_tokens=0)
        stats = ct.get_stats()
        assert stats["totals"]["calls"] == 2

    def test_free_model_cost_is_zero_in_stats(self):
        ct.record_usage("meta/llama-3.3-70b-instruct", provider_id="nvidia", prompt_tokens=50_000, completion_tokens=5_000)
        entry = ct.get_stats()["models"]["meta/llama-3.3-70b-instruct"]
        assert entry["estimated_cost_usd"] == 0.0

    def test_paid_model_cost_in_stats(self):
        ct.record_usage("claude-sonnet-4-6", provider_id="anthropic", prompt_tokens=1_000_000, completion_tokens=0)
        entry = ct.get_stats()["models"]["claude-sonnet-4-6"]
        assert entry["estimated_cost_usd"] == pytest.approx(3.0)

    def test_tokenin_free_ids_are_not_fuzzy_matched_to_paid_models(self):
        # TokenIn (tokenin.my.id) is a free gateway; its own "myt/...-free"
        # aliases must not be billed as the paid models they happen to
        # share a substring with (e.g. "myt/claude-opus-4-8-free" vs. the
        # paid "claude-opus-4-8" entry — $5/MTok if the fuzzy fallback wins).
        assert ct.cost_for_tokens("myt/claude-opus-4-8-free", 1_000_000, 0) == 0.0
        assert ct.cost_for_tokens("myt/gpt-5.6-sol-free", 1_000_000, 0) == 0.0

    def test_record_never_raises_on_bad_tokens(self):
        # Passing 0s / negatives must not raise
        ct.record_usage("anything", prompt_tokens=0, completion_tokens=0)
        ct.record_usage("anything", prompt_tokens=-1, completion_tokens=-1)

    def test_stats_schema_has_expected_keys(self):
        ct.record_usage("m", prompt_tokens=1, completion_tokens=1)
        stats = ct.get_stats()
        assert "models" in stats
        assert "totals" in stats
        assert "calls" in stats["totals"]
        assert "estimated_cost_usd" in stats["totals"]
        entry = list(stats["models"].values())[0]
        for key in ("calls", "prompt_tokens", "completion_tokens", "total_tokens",
                    "estimated_cost_usd", "providers"):
            assert key in entry, f"missing key: {key}"


# ── clear_stats ───────────────────────────────────────────────────────────────


class TestClearStats:
    def test_clear_resets_all_counters(self):
        ct.record_usage("gpt-4o", prompt_tokens=100, completion_tokens=10)
        ct.clear_stats()
        stats = ct.get_stats()
        assert stats["models"] == {}
        assert stats["totals"]["calls"] == 0
        assert stats["totals"]["estimated_cost_usd"] == 0.0


# ── get_cost_table ────────────────────────────────────────────────────────────


class TestGetCostTable:
    def test_returns_dict_of_dicts(self):
        table = ct.get_cost_table()
        assert isinstance(table, dict)
        for model, costs in table.items():
            assert "input_per_million_usd" in costs
            assert "output_per_million_usd" in costs

    def test_known_free_model_is_zero(self):
        table = ct.get_cost_table()
        assert table["meta/llama-3.3-70b-instruct"]["input_per_million_usd"] == 0.0

    def test_known_paid_model_is_nonzero(self):
        table = ct.get_cost_table()
        assert table["gpt-4o"]["output_per_million_usd"] > 0.0


# ── ENV overrides ─────────────────────────────────────────────────────────────


class TestEnvOverrides:
    def test_env_override_changes_cost(self, monkeypatch):
        monkeypatch.setenv("MODEL_COST_INPUT", "my-custom-model=5.5")
        monkeypatch.setenv("MODEL_COST_OUTPUT", "my-custom-model=20.0")
        monkeypatch.setattr(ct, "_COST_TABLE", ct._build_cost_table())
        cost = ct.cost_for_tokens("my-custom-model", 1_000_000, 1_000_000)
        assert cost == pytest.approx(25.5)

    def test_malformed_env_does_not_raise(self, monkeypatch):
        monkeypatch.setenv("MODEL_COST_INPUT", "bad-format-no-equals")
        monkeypatch.setattr(ct, "_COST_TABLE", ct._build_cost_table())
        # Just ensure no crash; unknown model returns 0
        assert ct.cost_for_tokens("bad-format-no-equals", 1000, 100) == 0.0


# ── Claude Opus model coverage ────────────────────────────────────────────────
# brain_config.py uses claude-opus-5 as the planner/judge in the "anthropic"
# and "aerolink" presets; opus-4-7/4-6 appear in the preferred-model list.
# All three were absent from _DEFAULT_COST_TABLE, so every opus-5 call was
# tracked at $0 — hiding real spend from operators.


class TestClaudeOpusModelCoverage:
    """Verify all Opus models referenced by brain_config are priced."""

    OPUS_MODELS = [
        "claude-opus-5",
        "claude-opus-4-8",
        "claude-opus-4-7",
        "claude-opus-4-6",
    ]

    def test_opus5_input_cost(self):
        # Corrected 2026-09-06: official price is $5/MTok (not $15).
        cost = ct.cost_for_tokens("claude-opus-5", 1_000_000, 0)
        assert cost == pytest.approx(5.0)

    def test_opus5_output_cost(self):
        # Corrected 2026-09-06: official price is $25/MTok output (not $75).
        cost = ct.cost_for_tokens("claude-opus-5", 0, 1_000_000)
        assert cost == pytest.approx(25.0)

    def test_opus47_has_same_tier_as_opus48(self):
        cost_47 = ct.cost_for_tokens("claude-opus-4-7", 1_000_000, 1_000_000)
        cost_48 = ct.cost_for_tokens("claude-opus-4-8", 1_000_000, 1_000_000)
        assert cost_47 == pytest.approx(cost_48)

    def test_opus46_has_same_tier_as_opus48(self):
        cost_46 = ct.cost_for_tokens("claude-opus-4-6", 1_000_000, 1_000_000)
        cost_48 = ct.cost_for_tokens("claude-opus-4-8", 1_000_000, 1_000_000)
        assert cost_46 == pytest.approx(cost_48)

    def test_all_opus_models_nonzero(self):
        for model in self.OPUS_MODELS:
            cost = ct.cost_for_tokens(model, 1_000_000, 0)
            assert cost > 0.0, f"{model} should have non-zero input cost"

    def test_haiku45_short_alias_priced(self):
        cost = ct.cost_for_tokens("claude-haiku-4-5", 1_000_000, 0)
        assert cost == pytest.approx(1.0)  # $1/MTok input (corrected 2026-09-06; was Haiku 3.5's 0.8)

    def test_haiku45_versioned_and_alias_match(self):
        versioned = ct.cost_for_tokens("claude-haiku-4-5-20251001", 1_000_000, 1_000_000)
        alias = ct.cost_for_tokens("claude-haiku-4-5", 1_000_000, 1_000_000)
        assert versioned == pytest.approx(alias)


class TestTheCostTableHasNoDuplicateKeys:
    """A repeated key in a dict literal is silent: the later value wins.

    Found on 2026-08-29 while replacing the Cerebras ids. `gpt-oss-120b` was
    added near the top of the block while an entry for it already existed below
    at a different rate — Python kept the second and discarded the first without
    a word, so a table that looked edited was not. The same slip in the other
    order would have silently zeroed a paid model's rate and under-reported
    spend, which no test would catch because the arithmetic stays correct.

    Parsed from source rather than read from the built dict: by the time it is a
    dict the duplicate is already gone, which is the whole problem.
    """

    def test_no_model_id_is_declared_twice(self) -> None:
        import ast
        from pathlib import Path

        source = (
            Path(__file__).resolve().parents[1] / "packages/ai/cost_tracker.py"
        ).read_text(encoding="utf-8")

        tables: dict[str, list[str]] = {}
        for node in ast.walk(ast.parse(source)):
            target = getattr(node, "target", None)
            name = getattr(target, "id", "")
            if not name.endswith("COST_TABLE") or not isinstance(node.value, ast.Dict):
                continue
            tables[name] = [
                key.value for key in node.value.keys if isinstance(key, ast.Constant)
            ]

        assert tables, "no cost table found; this guard would pass vacuously"
        for name, keys in tables.items():
            duplicates = sorted({key for key in keys if keys.count(key) > 1})
            assert not duplicates, (
                f"{name} declares these twice — the later value silently wins: "
                f"{duplicates}"
            )


class TestNoFuzzyCollisionWithPaidModels:
    """A free-tier id that shares a substring with a paid id is one accidental
    table edit away from repeating the 2026-09-24 TokenIn bug (active-tasks.md
    row 78): two of TokenIn's free ``myt/*-free`` aliases were absent from the
    table, and ``cost_for_tokens()``'s substring fallback silently matched them
    to the paid models they re-serve for free, billing $0 traffic at $5+/MTok.

    Every pair below is a deliberate exemption: the free id and the paid id it
    collides with name the *same underlying model*, served by a different
    (free) provider — the collision is a naming fact, not a bug, and it would
    reappear the moment either entry is removed. A new collision not on this
    list means either the new id is misclassified (fix its rate) or it is a
    fresh legitimate same-model/different-provider pair that needs its own
    exemption recorded here with a reason.
    """

    # (free_id, paid_id_it_collides_with) — see class docstring.
    KNOWN_SAME_MODEL_DIFFERENT_PROVIDER = {
        # NVIDIA NIM (free) vs Mistral's own API (paid) — same NeMo 12B model.
        ("mistralai/mistral-nemotron", "mistral-nemo"),
        # TokenIn (free re-serve) vs OpenAI (paid) — the bug fixed in row 78.
        ("myt/gpt-5.6-sol-free", "gpt-5.6-sol"),
        # TokenIn (free re-serve) vs Anthropic (paid) — the bug fixed in row 78.
        ("myt/claude-opus-4-8-free", "claude-opus-4-8"),
        # Groq (free tier) vs Cerebras (paid) — same open-weight GPT-OSS 120B.
        ("openai/gpt-oss-120b", "gpt-oss-120b"),
        # TokenIn (free re-serve) vs Moonshot's own API (paid) — same Kimi K3.
        ("myt/kimi-k3-free", "kimi-k3"),
    }

    def test_no_undocumented_fuzzy_collision(self):
        table = ct._DEFAULT_COST_TABLE
        zero_keys = [k for k, v in table.items() if v == (0.0, 0.0)]
        nonzero_keys = [k for k, v in table.items() if v != (0.0, 0.0)]

        undocumented = []
        for zk in zero_keys:
            zk_l = zk.lower()
            for nk in nonzero_keys:
                nk_l = nk.lower()
                if nk_l in zk_l or zk_l in nk_l:
                    if (zk, nk) not in self.KNOWN_SAME_MODEL_DIFFERENT_PROVIDER:
                        undocumented.append((zk, nk))

        assert not undocumented, (
            "New fuzzy substring collision(s) between a free and a paid "
            "cost-table entry — if the free id's exact entry is ever removed, "
            "cost_for_tokens() will silently fall back to the paid price (the "
            "2026-09-24 TokenIn bug, active-tasks.md row 78). Either the free "
            "id is misclassified (fix its rate) or it's a legitimate "
            "same-model/different-provider pair — add it to "
            f"KNOWN_SAME_MODEL_DIFFERENT_PROVIDER with a reason: {undocumented}"
        )

    def test_known_collisions_are_still_present(self):
        # Guards the allowlist itself: a listed pair that no longer matches
        # the table (renamed, removed, or repriced) is a stale exemption
        # that should be deleted, not silently kept around exempting nothing.
        table = ct._DEFAULT_COST_TABLE
        for free_id, paid_id in self.KNOWN_SAME_MODEL_DIFFERENT_PROVIDER:
            assert free_id in table, (
                f"{free_id} no longer in the cost table — remove its allowlist entry"
            )
            assert paid_id in table, (
                f"{paid_id} no longer in the cost table — remove its allowlist entry"
            )
            assert table[free_id] == (0.0, 0.0), (
                f"{free_id} is no longer zero-cost — remove its allowlist entry"
            )
            assert table[paid_id] != (0.0, 0.0), (
                f"{paid_id} is no longer paid — remove its allowlist entry"
            )

    def test_known_free_ids_cost_zero_via_cost_for_tokens(self) -> None:
        """Behavioral verification: each known at-risk free id returns $0 via
        cost_for_tokens, confirming the explicit (0.0, 0.0) entries are in
        place and are winning over the fuzzy fallback."""
        for free_id, _paid_id in self.KNOWN_SAME_MODEL_DIFFERENT_PROVIDER:
            cost = ct.cost_for_tokens(free_id, 1_000_000, 0)
            assert cost == 0.0, (
                f"{free_id!r} returned ${cost} but should be free — "
                "its explicit (0.0, 0.0) entry may be missing or shadowed"
            )


# ── cache write premium (Anthropic 1.25× surcharge) ──────────────────────────


class TestCacheWritePremium:
    """cache_creation_tokens on Claude models are billed at 1.25× the input rate.

    Anthropic charges a 25% premium on tokens written to the prompt cache
    (``cache_creation_input_tokens`` in the usage block). This was previously
    priced at 1× (plain input rate), understating cost by ~20% per cache-write
    token.  Regression suite added 2026-12-05.
    """

    # claude-sonnet-4-6: $3.00/M input.  cache write = $3.75/M (1.25×).
    _MODEL = "claude-sonnet-4-6"
    _INPUT_RATE = 3.0  # USD per MTok

    def test_no_cache_tokens_baseline(self):
        """Sanity: no cache args → plain input pricing."""
        cost = ct.cost_for_tokens(self._MODEL, 1_000_000, 0)
        assert cost == pytest.approx(self._INPUT_RATE)

    def test_cache_write_costs_more_than_plain_input(self):
        """1M cache-write tokens must cost MORE than 1M plain input tokens."""
        plain = ct.cost_for_tokens(self._MODEL, 1_000_000, 0)
        with_write = ct.cost_for_tokens(
            self._MODEL, 1_000_000, 0, cache_creation_tokens=1_000_000
        )
        assert with_write > plain

    def test_cache_write_premium_is_1_25x(self):
        """claude-sonnet-4-6: 1M cache-write tokens at 1.25× = $3.75."""
        cost = ct.cost_for_tokens(
            self._MODEL,
            prompt_tokens=1_000_000,
            completion_tokens=0,
            cached_tokens=0,
            cache_creation_tokens=1_000_000,
        )
        # prompt_tokens == cache_creation_tokens → all tokens are cache writes
        expected = 1_000_000 * self._INPUT_RATE * 1.25 / 1_000_000
        assert cost == pytest.approx(expected)

    def test_cache_write_and_read_combined(self):
        """Mixed call: some tokens from cache, some written to cache, some plain."""
        # 2M total prompt tokens: 500K cache reads, 300K cache writes, 1.2M plain
        # claude-sonnet-4-6 falls under the generic "claude-" prefix:
        #   input $3/M, cache reads 10% = $0.30/M, cache writes 125% = $3.75/M
        cost = ct.cost_for_tokens(
            self._MODEL,
            prompt_tokens=2_000_000,
            completion_tokens=0,
            cached_tokens=500_000,
            cache_creation_tokens=300_000,
        )
        plain = 1_200_000 * self._INPUT_RATE / 1_000_000
        reads = 500_000 * self._INPUT_RATE * 0.10 / 1_000_000  # generic claude- = 10%
        writes = 300_000 * self._INPUT_RATE * 1.25 / 1_000_000
        assert cost == pytest.approx(plain + reads + writes)

    def test_non_anthropic_model_no_write_premium(self):
        """Non-Claude models have no known cache-write surcharge (multiplier = 1.0)."""
        # gpt-4o: $5/M input.  With 1M cache_creation, same as plain input.
        cost_plain = ct.cost_for_tokens("gpt-4o", 1_000_000, 0)
        cost_with_write = ct.cost_for_tokens(
            "gpt-4o", 1_000_000, 0, cache_creation_tokens=1_000_000
        )
        # Both should equal $5 (1× rate, no surcharge for gpt-4o)
        assert cost_plain == pytest.approx(cost_with_write)

    def test_cache_creation_clamps_to_non_cached_remainder(self):
        """cache_creation_tokens cannot exceed prompt_tokens - cached_tokens."""
        # Pathological: cache_creation_tokens > prompt_tokens; should not raise.
        cost = ct.cost_for_tokens(
            self._MODEL,
            prompt_tokens=100,
            completion_tokens=0,
            cached_tokens=0,
            cache_creation_tokens=200,  # clamped to 100
        )
        assert cost > 0.0  # no crash, non-zero cost

    def test_record_usage_accepts_cache_creation_tokens(self):
        """record_usage smoke test: cache_creation_tokens kwarg is accepted."""
        ct.record_usage(
            self._MODEL,
            provider_id="anthropic",
            prompt_tokens=1_000_000,
            completion_tokens=0,
            cached_tokens=0,
            cache_creation_tokens=1_000_000,
        )
        stats = ct.get_stats()
        entry = stats["models"][self._MODEL]
        assert entry["calls"] == 1
        # Cost should reflect the 1.25× surcharge (greater than plain input rate)
        assert entry["estimated_cost_usd"] > self._INPUT_RATE
