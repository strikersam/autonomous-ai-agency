"""Research signal intake: bounded score normalisation, dedupe, recording.

Conventions follow ``ENGINEERING_STANDARDS.md`` -- module logger named after
the module, lazy ``%s`` formatting in log calls, and only the exceptions we
expect named explicitly.  Public helpers never mutate their input.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, replace
from typing import Iterable, List, Sequence

__all__ = [
    "ResearchSignal",
    "SignalRecorder",
    "dedupe_signals",
    "normalise_signals",
]

log = logging.getLogger(__name__)

SCORE_MIN = 0.0
SCORE_MAX = 1.0
MAX_SIGNALS = 1000


@dataclass(frozen=True)
class ResearchSignal:
    """One observed research signal.

    ``score`` is stored raw; use :func:`normalise_signals` to get bounded
    output.  Frozen so callers cannot mutate what they passed in.
    """

    source: str
    key: str
    score: float
    text: str = ""


def _clamp(value: float) -> float:
    """Coerce ``value`` into ``[SCORE_MIN, SCORE_MAX]`` without NaN/inf."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return SCORE_MIN
    if math.isnan(number) or math.isinf(number):
        return SCORE_MIN
    if number < SCORE_MIN:
        return SCORE_MIN
    if number > SCORE_MAX:
        return SCORE_MAX
    return number


def normalise_signals(signals: Sequence[ResearchSignal]) -> List[ResearchSignal]:
    """Return a NEW list whose scores are bounded to ``[0, 1]``.

    The input sequence is never mutated -- frozen dataclasses make that free,
    but we still build a fresh list so callers keep their own ordering object.
    """
    if signals is None:
        return []
    return [replace(signal, score=_clamp(signal.score)) for signal in signals]


def dedupe_signals(
    signals: Iterable[ResearchSignal],
) -> List[ResearchSignal]:
    """Drop repeats, keeping the FIRST occurrence of each ``key``.

    Returns a new list; the caller's iterable is untouched.
    """
    if signals is None:
        return []
    seen = set()
    unique: List[ResearchSignal] = []
    dropped = 0
    for signal in signals:
        key = signal.key
        if key in seen:
            dropped += 1
            continue
        seen.add(key)
        unique.append(signal)
    if dropped:
        log.info(
            "Deduplicated research signals: kept=%d dropped=%d", len(unique), dropped
        )
    return unique


class SignalRecorder:
    """In-memory recorder that scores, dedupes and caps incoming signals."""

    def __init__(self, limit: int = MAX_SIGNALS) -> None:
        self._limit = max(1, int(limit))
        self._signals: List[ResearchSignal] = []
        self._seen = set()

    @property
    def signals(self) -> Sequence[ResearchSignal]:
        return tuple(self._signals)

    def __len__(self) -> int:
        return len(self._signals)

    def record(self, signal: ResearchSignal) -> bool:
        """Store one signal; return ``True`` when it was kept.

        Scores are clamped before comparison, duplicates (first wins) are
        refused, and the oldest entry is evicted once ``limit`` is reached.
        """
        if signal is None:
            log.warning("record() called with no signal -- ignored")
            return False

        bounded = replace(signal, score=_clamp(signal.score))
        if bounded.key in self._seen:
            log.debug(
                "Duplicate research signal ignored: source=%s key=%s",
                bounded.source,
                bounded.key,
            )
            return False

        self._seen.add(bounded.key)
        self._signals.append(bounded)
        log.info(
            "Recorded research signal: source=%s key=%s score=%.3f total=%d",
            bounded.source,
            bounded.key,
            bounded.score,
            len(self._signals),
        )
        if len(self._signals) > self._limit:
            evicted = self._signals.pop(0)
            self._seen.discard(evicted.key)
            log.warning(
                "Signal limit %d reached -- evicted oldest key=%s",
                self._limit,
                evicted.key,
            )
        return True

    def reset(self) -> None:
        self._signals.clear()
        self._seen.clear()
        log.info("Research signal recorder reset")
