"""Tests for ``agent.research_signals``.

The dedupe contract asserted here is the one the module actually implements:

* ``dedupe_signals`` keys on ``ResearchSignal.key`` (NOT on ``(source, id)`` --
  ``ResearchSignal`` has no ``id`` field, and ``key`` is already the identity
  callers give it, so keying on it is the wider contract).
* The FIRST occurrence of each key wins; later repeats are dropped.
* Input order is preserved and the caller's list/iterable is never mutated:
  a new list is returned.
* ``None`` in yields an empty list; so does an empty sequence.

If a future change wants last-wins or ``(source, key)`` pair keying, change the
implementation AND the expectations here together -- the two must not drift.
"""

from __future__ import annotations

import pytest

import agent.research_signals as research_signals
from agent.research_signals import (
    SCORE_MAX,
    SCORE_MIN,
    ResearchSignal,
    SignalRecorder,
    dedupe_signals,
    normalise_signals,
)


def _signal(key: str, score: float, source: str = "web", text: str = "") -> ResearchSignal:
    return ResearchSignal(source=source, key=key, score=score, text=text)


def test_public_api_surface_is_exported() -> None:
    """``__all__`` names exactly the public helpers, and they resolve."""
    assert sorted(research_signals.__all__) == [
        "ResearchSignal",
        "SignalRecorder",
        "dedupe_signals",
        "normalise_signals",
    ]
    assert research_signals.SCORE_MIN == SCORE_MIN == 0.0
    assert research_signals.SCORE_MAX == SCORE_MAX == 1.0


def test_dedupe_signals_keeps_first_occurrence_without_mutating_input() -> None:
    """First wins per ``key``, order preserved, caller's list untouched."""
    incoming = [
        _signal("a", 0.9),
        _signal("b", 0.1),
        _signal("a", 0.2),  # repeat -- must be dropped
        _signal("a", 0.7),  # repeat -- must be dropped
        _signal("c", 0.5),
    ]
    snapshot = list(incoming)

    result = dedupe_signals(incoming)

    assert [s.key for s in result] == ["a", "b", "c"]
    # First occurrence wins: score is 0.9, not the later 0.2 / 0.7.
    assert result[0].score == 0.9
    assert result is not incoming
    assert incoming == snapshot  # non-mutating


def test_dedupe_signals_accepts_any_iterable_and_handles_none() -> None:
    assert dedupe_signals(iter([_signal("a", 0.5), _signal("a", 0.5)])) == [
        _signal("a", 0.5)
    ]
    assert dedupe_signals(None) == []
    assert dedupe_signals([]) == []


def test_dedupe_signals_with_distinct_keys_is_order_preserving() -> None:
    incoming = [_signal(k, 0.5) for k in ("z", "y", "x")]

    assert [s.key for s in dedupe_signals(incoming)] == ["z", "y", "x"]


def test_normalise_signals_bounds_scores_without_mutating_input() -> None:
    incoming = [_signal("a", -3.0), _signal("b", 42.0), _signal("c", 0.5)]
    snapshot = list(incoming)

    result = normalise_signals(incoming)

    assert [s.score for s in result] == [SCORE_MIN, SCORE_MAX, 0.5]
    assert incoming == snapshot
    assert normalise_signals(None) == []
    assert normalise_signals([]) == []


def test_normalise_signals_maps_nan_and_garbage_to_minimum() -> None:
    incoming = [_signal("a", float("nan")), _signal("b", float("inf")), _signal("c", "nope")]

    assert [s.score for s in normalise_signals(incoming)] == [
        SCORE_MIN,
        SCORE_MIN,
        SCORE_MIN,
    ]


def test_normalise_signals_preserves_other_fields() -> None:
    incoming = [_signal("a", 99.0, source="feed", text="hello")]

    (normalised,) = normalise_signals(incoming)

    assert normalised.source == "feed"
    assert normalised.text == "hello"
    assert normalised.score == SCORE_MAX


def test_record_clamps_score_and_refuses_duplicates() -> None:
    recorder = SignalRecorder(limit=3)

    assert recorder.record(_signal("a", 5.0)) is True
    assert recorder.signals[0].score == SCORE_MAX
    assert recorder.record(_signal("a", 0.5)) is False
    assert recorder.record(None) is False
    assert len(recorder) == 1


def test_record_evicts_oldest_beyond_limit() -> None:
    recorder = SignalRecorder(limit=2)

    assert recorder.record(_signal("a", 0.1)) is True
    assert recorder.record(_signal("b", 0.2)) is True
    assert recorder.record(_signal("c", 0.3)) is True

    assert [s.key for s in recorder.signals] == ["b", "c"]
    # Eviction frees the key again, so "a" can be recorded afresh.
    assert recorder.record(_signal("a", 0.4)) is True


def test_reset_clears_state() -> None:
    recorder = SignalRecorder()
    recorder.record(_signal("a", 0.5))

    recorder.reset()

    assert len(recorder) == 0
    assert recorder.record(_signal("a", 0.5)) is True


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
