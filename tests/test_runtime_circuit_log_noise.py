"""A runtime that stays down warns once, not on every 30 s re-open (2026-12-05)."""
from __future__ import annotations

import logging

import pytest

from runtimes.health import CB_FAILURE_THRESHOLD, CircuitState


def test_only_the_first_open_is_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    circuit = CircuitState(runtime_id="e2b")
    with caplog.at_level(logging.DEBUG, logger="qwen-proxy"):
        for _ in range(CB_FAILURE_THRESHOLD):
            circuit.record_failure()
        for _ in range(3):  # each recovery window lets one probe fail and re-open
            circuit.open_since = None
            circuit.record_failure()
    opens = [r for r in caplog.records if "Circuit OPEN" in r.getMessage()]
    assert [r.levelno for r in opens] == [logging.WARNING] + [logging.DEBUG] * 3
