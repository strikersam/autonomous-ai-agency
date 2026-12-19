"""Noise-floor keep rule: keep a harness change only if it beats run-to-run noise.

Scoring the same unchanged harness twice rarely gives identical scores, so a candidate that
"wins" by less than that wobble is measurement noise, not an improvement. Pure helpers over
per-case scores: no file I/O, no environment, no model calls. Not wired into any loop yet.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class KeepDecision:
    """Verdict of ``keep_change``: ``keep`` plus the numbers and the failing check in ``reason``."""

    keep: bool
    reason: str
    delta: float = 0.0
    noise: float = 0.0


def _mean(xs: Sequence[float]) -> float:
    return sum(xs) / len(xs)


def _valid(name: str, xs: Sequence[float]) -> str | None:
    if not xs:
        return f"{name} is empty"
    if any(not math.isfinite(x) for x in xs):
        return f"{name} has a non-finite score"
    return None


def noise_floor(base: Sequence[float], base_repeat: Sequence[float]) -> float:
    """Mean absolute per-case gap between two scorings of the same unchanged harness."""
    if len(base) != len(base_repeat) or not base:
        raise ValueError("base and base_repeat need the same non-zero number of cases")
    return _mean([abs(a - b) for a, b in zip(base, base_repeat)])


def keep_change(
    candidate: Sequence[float],
    base: Sequence[float],
    base_repeat: Sequence[float],
    min_effect: float = 0.0,
    held_out_candidate: Sequence[float] | None = None,
    held_out_base: Sequence[float] | None = None,
) -> KeepDecision:
    """Keep only if the mean gain over ``base`` exceeds noise plus ``min_effect``.

    All score lists are per case, aligned by case. When held-out scores are given, the gain
    on cases kept out of the search must also be positive. Never raises on bad numeric input (empty, mismatched or non-finite scores); non-numeric types are out of contract.
    """
    for name, xs in (("candidate", candidate), ("base", base), ("base_repeat", base_repeat)):
        problem = _valid(name, xs)
        if problem:
            return KeepDecision(False, f"reject: {problem}")
    if not len(candidate) == len(base) == len(base_repeat):
        return KeepDecision(False, "reject: score lists differ in length")
    if not math.isfinite(min_effect) or min_effect < 0:
        return KeepDecision(False, "reject: min_effect must be a finite number >= 0")
    noise = noise_floor(base, base_repeat)
    delta = _mean(candidate) - _mean(base)
    if delta <= noise + min_effect:
        return KeepDecision(
            False,
            f"reject: gain {delta:.4f} does not exceed noise {noise:.4f} + min effect {min_effect:.4f}",
            delta,
            noise,
        )
    if held_out_candidate is not None or held_out_base is not None:
        if held_out_candidate is None or held_out_base is None:
            return KeepDecision(False, "reject: held-out needs both candidate and base", delta, noise)
        for name, xs in (("held_out_candidate", held_out_candidate), ("held_out_base", held_out_base)):
            problem = _valid(name, xs)
            if problem:
                return KeepDecision(False, f"reject: {problem}", delta, noise)
        if len(held_out_candidate) != len(held_out_base):
            return KeepDecision(False, "reject: held-out lists differ in length", delta, noise)
        held_delta = _mean(held_out_candidate) - _mean(held_out_base)
        if held_delta <= 0:
            return KeepDecision(
                False, f"reject: held-out gain {held_delta:.4f} is not positive", delta, noise
            )
    return KeepDecision(True, f"keep: gain {delta:.4f} beats noise {noise:.4f} + {min_effect:.4f}", delta, noise)
