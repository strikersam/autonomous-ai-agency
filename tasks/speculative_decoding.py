"""tasks/speculative_decoding.py — draft+target fusion for speculative decoding.

Smallest user-visible slice of a Spec-MK style draft+target fusion path:

* :class:`SpeculativeFusionConfig` — the validated draft/target contract;
* :func:`validate_fusion_config` — one entry point that turns loose mapping data
  into a config, raising :class:`FusionConfigError` on bad input;
* :func:`compose_draft_target` — a deterministic function that composes a draft
  proposal with a target verification step and reports acceptance statistics
  (the speculative-decoding gain metric).

No GPU/kernel code lives here: target verification is expressed as per-token
confidence supplied by the caller, so the composition is pure and testable.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator

log = logging.getLogger("qwen-proxy")

__all__ = [
    "FusionConfigError",
    "SpeculativeFusionConfig",
    "AcceptanceStats",
    "validate_fusion_config",
    "compose_draft_target",
]

MAX_DRAFT_LENGTH = 64
MAX_LOOKAHED_FALLBACK = 8


class FusionConfigError(ValueError):
    """Raised when a draft+target fusion configuration cannot be satisfied."""


class SpeculativeFusionConfig(BaseModel):
    """Validated draft+target fusion contract."""

    model_config = ConfigDict(extra="forbid")

    draft_model: str = Field(min_length=1)
    target_model: str = Field(min_length=1)
    draft_length: int = Field(default=4, ge=1, le=MAX_DRAFT_LENGTH)
    max_lookahead: int = Field(default=8, ge=1, le=4096)
    accept_threshold: float = Field(default=0.0, ge=0.0, le=1.0)

    @field_validator("draft_model", "target_model")
    @classmethod
    def _no_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("model name must not be blank")
        return stripped

    @field_validator("accept_threshold")
    @classmethod
    def _finite_threshold(cls, value: float) -> float:
        if value != value:  # NaN, the only float that is not equal to itself
            raise ValueError("accept_threshold must be finite")
        return value

    def model_post_init(self, __context: Any) -> None:
        draft = self.draft_model
        target = self.target_model
        if draft.casefold() == target.casefold():
            raise FusionConfigError(
                f"speculative fusion needs distinct models (got {draft!r})"
            )
        if self.draft_length > self.max_lookahead:
            raise FusionConfigError(
                "speculative fusion draft_length "
                f"({self.draft_length}) exceeds max_lookahead ({self.max_lookahead})"
            )


@dataclass(frozen=True)
class AcceptanceStats:
    """Acceptance statistics for one composed speculative decoding step."""

    draft_model: str
    target_model: str
    proposed_tokens: int
    accepted_tokens: int
    rejected_tokens: int
    emitted_tokens: int
    first_rejection_index: int | None
    acceptance_rate: float
    tokens_per_step: float
    gain_vs_baseline: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "draft_model": self.draft_model,
            "target_model": self.target_model,
            "proposed_tokens": self.proposed_tokens,
            "accepted_tokens": self.accepted_tokens,
            "rejected_tokens": self.rejected_tokens,
            "emitted_tokens": self.emitted_tokens,
            "first_rejection_index": self.first_rejection_index,
            "acceptance_rate": self.acceptance_rate,
            "tokens_per_step": self.tokens_per_step,
            "gain_vs_baseline": self.gain_vs_baseline,
        }


def validate_fusion_config(config: Mapping[str, Any] | SpeculativeFusionConfig) -> SpeculativeFusionConfig:
    """Validate a draft+target fusion configuration.

    Accepts either an already-built config or loose mapping data. Raises
    :class:`FusionConfigError` with a stable ``speculative fusion`` prefix so
    callers can branch on the message without importing pydantic internals.
    """

    if isinstance(config, SpeculativeFusionConfig):
        validated = config
    else:
        try:
            validated = SpeculativeFusionConfig.model_validate(dict(config))
        except FusionConfigError:
            raise
        except Exception as exc:  # pydantic validation surface, kept narrow
            raise FusionConfigError(f"speculative fusion config invalid: {exc}") from exc

    log.debug(
        "speculative fusion config validated draft=%s target=%s draft_length=%s",
        validated.draft_model,
        validated.target_model,
        validated.draft_length,
    )
    return validated


def compose_draft_target(
    config: SpeculativeFusionConfig | Mapping[str, Any],
    draft_proposal: Sequence[str],
    target_scores: Sequence[float],
    target_bonus: str | None = None,
) -> AcceptanceStats:
    """Compose a draft proposal with a target verification step.

    Verification is prefix based, exactly as in speculative decoding: the target
    accepts the leading drafted tokens whose confidence meets
    ``config.accept_threshold`` and stops at the first rejection. When the target
    rejects at least one token and supplies ``target_bonus``, that bonus token is
    emitted as well, which is where the decoding speedup comes from.

    The function is pure and deterministic: identical inputs yield identical
    statistics, no RNG and no clocks.
    """

    validated = validate_fusion_config(config)

    if len(target_scores) != len(draft_proposal):
        raise FusionConfigError(
            "speculative fusion target_scores length "
            f"({len(target_scores)}) does not match draft proposal length "
            f"({len(draft_proposal)})"
        )

    budget = min(validated.draft_length, validated.max_lookahead, len(draft_proposal))
    proposed = 0
    accepted = 0
    first_rejection_index: int | None = None

    for index in range(budget):
        proposed += 1
        if target_scores[index] >= validated.accept_threshold:
            accepted += 1
            continue
        first_rejection_index = index
        break

    rejected = proposed - accepted
    emitted = accepted + (1 if rejected and target_bonus is not None else 0)

    stats = AcceptanceStats(
        draft_model=validated.draft_model,
        target_model=validated.target_model,
        proposed_tokens=proposed,
        accepted_tokens=accepted,
        rejected_tokens=rejected,
        emitted_tokens=emitted,
        first_rejection_index=first_rejection_index,
        acceptance_rate=(accepted / proposed) if proposed else 0.0,
        tokens_per_step=float(emitted),
        gain_vs_baseline=float(emitted) if emitted else 0.0,
    )

    log.info(
        "speculative fusion step draft=%s target=%s accepted=%d/%d rate=%.3f gain=%.3f",
        stats.draft_model,
        stats.target_model,
        stats.accepted_tokens,
        stats.proposed_tokens,
        stats.acceptance_rate,
        stats.gain_vs_baseline,
    )
    return stats
