"""tests/test_speculative_decoding.py — draft+target fusion slice."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tasks.speculative_decoding import (
    AcceptanceStats,
    FusionConfigError,
    SpeculativeFusionConfig,
    compose_draft_target,
    validate_fusion_config,
)


@pytest.fixture()
def fusion_config() -> dict[str, object]:
    return {
        "draft_model": "draft-1b",
        "target_model": "target-70b",
        "draft_length": 4,
        "max_lookahead": 8,
        "accept_threshold": 0.5,
    }


def test_validate_fusion_config_accepts_defaults() -> None:
    config = validate_fusion_config(
        {"draft_model": " draft-1b ", "target_model": "target-70b"}
    )
    assert isinstance(config, SpeculativeFusionConfig)
    assert config.draft_model == "draft-1b"
    assert config.target_model == "target-70b"
    assert config.draft_length == 4
    assert config.accept_threshold == 0.0


def test_validate_fusion_config_is_idempotent_for_built_config(fusion_config) -> None:
    built = SpeculativeFusionConfig.model_validate(fusion_config)
    assert validate_fusion_config(built) is built


@pytest.mark.parametrize(
    "payload",
    [
        {"draft_model": "draft", "target_model": "draft"},
        {"draft_model": "  ", "target_model": "target"},
        {"draft_model": "draft", "target_model": "target", "draft_length": 0},
        {"draft_model": "draft", "target_model": "target", "draft_length": 4,
         "max_lookahead": 2},
        {"draft_model": "draft", "target_model": "target", "accept_threshold": 1.5},
        {"draft_model": "draft", "target_model": "target", "unknown": 1},
    ],
)
def test_validate_fusion_config_rejects_bad_input(payload) -> None:
    with pytest.raises((FusionConfigError, ValidationError)):
        validate_fusion_config(payload)


def test_compose_draft_target_accepts_full_draft(fusion_config) -> None:
    stats = compose_draft_target(
        fusion_config, ["a", "b", "c", "d"], [0.9, 0.8, 0.7, 0.6]
    )
    assert isinstance(stats, AcceptanceStats)
    assert stats.proposed_tokens == 4
    assert stats.accepted_tokens == 4
    assert stats.rejected_tokens == 0
    assert stats.first_rejection_index is None
    assert stats.acceptance_rate == pytest.approx(1.0)
    assert stats.emitted_tokens == 4
    assert stats.tokens_per_step == pytest.approx(4.0)


def test_compose_draft_target_stops_at_first_rejection(fusion_config) -> None:
    stats = compose_draft_target(
        fusion_config, ["a", "b", "c"], [0.9, 0.1, 0.9], target_bonus="z"
    )
    assert stats.proposed_tokens == 2
    assert stats.accepted_tokens == 1
    assert stats.rejected_tokens == 1
    assert stats.first_rejection_index == 1
    assert stats.acceptance_rate == pytest.approx(0.5)
    assert stats.emitted_tokens == 2
    assert stats.gain_vs_baseline == pytest.approx(2.0)


def test_compose_draft_target_rejects_score_mismatch(fusion_config) -> None:
    with pytest.raises(FusionConfigError):
        compose_draft_target(fusion_config, ["a", "b"], [0.9])


def test_compose_draft_target_respects_draft_length_budget(fusion_config) -> None:
    stats = compose_draft_target(
        fusion_config, ["a", "b", "c", "d"], [0.9, 0.9, 0.9, 0.9]
    )
    assert stats.proposed_tokens == fusion_config["draft_length"]


def test_compose_draft_target_is_deterministic(fusion_config) -> None:
    proposal = ["a", "b", "c", "d"]
    scores = [0.9, 0.4, 0.9, 0.9]
    first = compose_draft_target(fusion_config, proposal, scores, target_bonus="z")
    second = compose_draft_target(fusion_config, proposal, scores, target_bonus="z")
    assert first.as_dict() == second.as_dict()


def test_compose_draft_target_rejects_unvalidated_mapping() -> None:
    with pytest.raises((FusionConfigError, ValidationError)):
        compose_draft_target(
            {"draft_model": "draft", "target_model": "draft"}, ["a"], [0.9]
        )
