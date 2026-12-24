"""tests/test_kpi.py \u2014 derived oversight/autonomy ratios on AutonomySnapshot.

Covers only behaviour that actually landed in agent/kpi.py:
the additive ``oversight_events`` member, the clamped ``oversight_count`` /
``autonomous_count`` counts, and the zero-division-guarded ``oversight_rate``
/ ``autonomy_ratio`` properties.
"""
from __future__ import annotations

import logging
import pytest

from agent.kpi import AutonomySnapshot

log = logging.getLogger(__name__)

PREEXISTING_FIELDS = {
    "total_sessions": 1,
    "total_plans": 2,
    "steps_applied": 8,
    "steps_failed": 3,
    "steps_skipped": 1,
    "commits_made": 4,
    "prs_created": 2,
    "approval_gates_passed": 5,
    "approval_gates_rejected": 1,
    "slices_executed": 4,
    "slices_failed": 0,
    "safety_blocks": 2,
    "uptime_seconds": 120,
    "events_logged": 9,
}


@pytest.fixture()
def normal_snapshot() -> AutonomySnapshot:
    return AutonomySnapshot(**PREEXISTING_FIELDS, oversight_events=2)


@pytest.fixture()
def empty_snapshot() -> AutonomySnapshot:
    return AutonomySnapshot()


def test_derived_ratios_for_a_normal_snapshot(normal_snapshot: AutonomySnapshot) -> None:
    log.debug("snapshot=%s", normal_snapshot.as_dict())
    # autonomous_count is machine-taken work: steps_applied + slices_executed
    assert normal_snapshot.oversight_count == 2
    assert normal_snapshot.autonomous_count == 12

    assert normal_snapshot.oversight_rate == pytest.approx(2 / 14)
    assert normal_snapshot.autonomy_ratio == pytest.approx(12 / 14)
    # the two derived ratios are complements
    assert normal_snapshot.oversight_rate + normal_snapshot.autonomy_ratio == pytest.approx(1.0)


def test_zero_division_guard_returns_none(empty_snapshot: AutonomySnapshot) -> None:
    assert empty_snapshot.oversight_count == 0
    assert empty_snapshot.autonomous_count == 0
    assert empty_snapshot.oversight_rate is None
    assert empty_snapshot.autonomy_ratio is None


def test_negative_counts_are_clamped_to_zero() -> None:
    snap = AutonomySnapshot(
        steps_applied=-5,
        slices_executed=-3,
        oversight_events=-2,
    )
    assert snap.oversight_count == 0
    assert snap.autonomous_count == 0
    # denominator is absent, not negative \u2014 None, never ZeroDivisionError
    assert snap.oversight_rate is None
    assert snap.autonomy_ratio is None


def test_negative_oversight_only_still_leaves_autonomous_ratio_defined() -> None:
    snap = AutonomySnapshot(steps_applied=3, slices_executed=1, oversight_events=-7)
    assert snap.oversight_count == 0
    assert snap.autonomous_count == 4
    assert snap.oversight_rate == 0.0
    assert snap.autonomy_ratio == 1.0


def test_existing_fields_are_unchanged(normal_snapshot: AutonomySnapshot) -> None:
    for name, expected in PREEXISTING_FIELDS.items():
        assert getattr(normal_snapshot, name) == expected
    # positional construction of the original 14 fields still works, in order
    positional = AutonomySnapshot(1, 2, 8, 3, 1, 4, 2, 5, 1, 4, 0, 2, 120, 9)
    assert positional.oversight_events == 0
    assert positional.steps_applied == 8
    assert positional.oversight_count == 0


def test_as_dict_has_the_14_original_keys_plus_oversight_events(
    normal_snapshot: AutonomySnapshot,
) -> None:
    d = normal_snapshot.as_dict()
    assert len(d) == 15
    for name in PREEXISTING_FIELDS:
        assert name in d
    assert d["oversight_events"] == 2
