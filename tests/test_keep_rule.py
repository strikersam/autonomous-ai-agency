from __future__ import annotations

import math

import pytest

from agent.keep_rule import keep_change, noise_floor

BASE = [0.5, 0.5, 0.5, 0.5]


def test_gain_beating_zero_noise_is_kept() -> None:
    d = keep_change([0.75, 0.5, 0.75, 0.5], BASE, BASE)
    assert d.keep and d.noise == 0.0 and d.delta == pytest.approx(0.125)


def test_gain_inside_noise_is_rejected() -> None:
    repeat = [0.75, 0.25, 0.75, 0.25]  # same harness scored again: mean gap 0.25
    d = keep_change([0.625, 0.5, 0.625, 0.5], BASE, repeat)
    assert not d.keep and "does not exceed noise" in d.reason


def test_min_effect_raises_the_bar() -> None:
    assert keep_change([0.75] * 4, BASE, BASE, min_effect=0.2).keep
    assert not keep_change([0.75] * 4, BASE, BASE, min_effect=0.25).keep


def test_held_out_regression_blocks_a_search_win() -> None:
    d = keep_change([0.9] * 4, BASE, BASE, held_out_candidate=[0.4, 0.4], held_out_base=[0.6, 0.6])
    assert not d.keep and "held-out" in d.reason


def test_held_out_gain_keeps() -> None:
    assert keep_change([0.9] * 4, BASE, BASE, held_out_candidate=[0.7], held_out_base=[0.6]).keep


def test_held_out_needs_both_sides() -> None:
    d = keep_change([0.9] * 4, BASE, BASE, held_out_candidate=[0.7])
    assert not d.keep and "both" in d.reason


@pytest.mark.parametrize(
    "cand",
    [[], [0.9, 0.9], [math.nan] * 4, [math.inf] * 4],
)
def test_bad_scores_reject_without_raising(cand: list[float]) -> None:
    assert not keep_change(cand, BASE, BASE).keep


def test_bad_min_effect_rejects() -> None:
    assert not keep_change([0.9] * 4, BASE, BASE, min_effect=-1).keep
    assert not keep_change([0.9] * 4, BASE, BASE, min_effect=math.nan).keep


def test_noise_floor_validates_lengths() -> None:
    with pytest.raises(ValueError):
        noise_floor([0.1], [0.1, 0.2])
