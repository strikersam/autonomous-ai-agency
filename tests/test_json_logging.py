"""packages/telemetry/json_logging.py — structured JSON log output (2026-12-03).

Tests verify:
* _JsonFormatter emits a valid single-line JSON record with the required fields.
* Exception info is captured in an ``exc`` field.
* configure_json_logging() replaces root logger handlers.
* configure_if_enabled() is a no-op when JSON_LOG_MODE is unset.
* configure_if_enabled() activates JSON logging when JSON_LOG_MODE=true.
* JSON output from a live log call is parseable and correct.
* The worker_main import still succeeds with JSON_LOG_MODE on.
* settings.is_json_log_mode reflects all truthy and falsy values.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from packages.telemetry.json_logging import _JsonFormatter, configure_json_logging

ROOT = Path(__file__).resolve().parent.parent


# ── _JsonFormatter unit tests ────────────────────────────────────────────────


def _make_record(msg: str = "hello", level: int = logging.INFO,
                 exc_info: bool = False) -> logging.LogRecord:
    logger = logging.getLogger("test.json_log")
    record = logger.makeRecord(
        "test.json_log", level, "some_module.py", 42, msg, (), None,
    )
    if exc_info:
        try:
            raise ValueError("boom")
        except ValueError:
            record.exc_info = sys.exc_info()
    return record


def test_formatter_emits_valid_json() -> None:
    fmt = _JsonFormatter()
    output = fmt.format(_make_record("test message"))
    parsed = json.loads(output)
    assert isinstance(parsed, dict)


def test_formatter_includes_required_fields() -> None:
    fmt = _JsonFormatter()
    parsed = json.loads(fmt.format(_make_record("hello world")))
    for field in ("ts", "level", "logger", "msg", "source"):
        assert field in parsed, f"missing field: {field}"


def test_formatter_level_is_correct_string() -> None:
    fmt = _JsonFormatter()
    record = _make_record("hi", level=logging.WARNING)
    parsed = json.loads(fmt.format(record))
    assert parsed["level"] == "WARNING"


def test_formatter_msg_matches_input() -> None:
    fmt = _JsonFormatter()
    parsed = json.loads(fmt.format(_make_record("specific message")))
    assert parsed["msg"] == "specific message"


def test_formatter_logger_matches_name() -> None:
    fmt = _JsonFormatter()
    parsed = json.loads(fmt.format(_make_record()))
    assert parsed["logger"] == "test.json_log"


def test_formatter_ts_is_iso8601_utc() -> None:
    fmt = _JsonFormatter()
    parsed = json.loads(fmt.format(_make_record()))
    ts = parsed["ts"]
    # Must end with "+00:00" (UTC offset)
    assert ts.endswith("+00:00"), ts


def test_formatter_source_contains_colon() -> None:
    fmt = _JsonFormatter()
    parsed = json.loads(fmt.format(_make_record()))
    # source is "file.py:lineno"
    assert ":" in parsed["source"]


def test_formatter_exc_field_absent_without_exception() -> None:
    fmt = _JsonFormatter()
    parsed = json.loads(fmt.format(_make_record()))
    assert "exc" not in parsed


def test_formatter_exc_field_present_with_exception() -> None:
    fmt = _JsonFormatter()
    record = _make_record(exc_info=True)
    parsed = json.loads(fmt.format(record))
    assert "exc" in parsed
    assert "ValueError" in parsed["exc"]


def test_formatter_produces_single_line() -> None:
    fmt = _JsonFormatter()
    output = fmt.format(_make_record("line\nwith\nnewlines"))
    # The JSON itself is one line (json.dumps default has no newlines)
    lines = output.strip().splitlines()
    assert len(lines) == 1


# ── configure_json_logging integration ──────────────────────────────────────


def test_configure_json_logging_replaces_handlers() -> None:
    root = logging.getLogger()
    original_handlers = root.handlers[:]
    try:
        configure_json_logging(level=logging.DEBUG)
        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0].formatter, _JsonFormatter)
    finally:
        for h in root.handlers[:]:
            root.removeHandler(h)
            h.close()
        for h in original_handlers:
            root.addHandler(h)


def test_configure_json_logging_output_is_parseable() -> None:
    root = logging.getLogger()
    original_handlers = root.handlers[:]
    from io import StringIO
    stream = StringIO()
    try:
        custom_handler = logging.StreamHandler(stream)
        custom_handler.setFormatter(_JsonFormatter())
        for h in root.handlers[:]:
            root.removeHandler(h)
        root.addHandler(custom_handler)
        logging.getLogger("json_log_test").info("hello from json mode")
        output = stream.getvalue().strip()
        parsed = json.loads(output)
        assert parsed["msg"] == "hello from json mode"
        assert parsed["level"] == "INFO"
    finally:
        for h in root.handlers[:]:
            root.removeHandler(h)
            h.close()
        for h in original_handlers:
            root.addHandler(h)


# ── configure_if_enabled ─────────────────────────────────────────────────────


def test_configure_if_enabled_noop_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    from packages.config import settings as _settings
    monkeypatch.setattr(_settings, "json_log_mode", "false")
    root = logging.getLogger()
    before = list(root.handlers)
    from packages.telemetry.json_logging import configure_if_enabled
    configure_if_enabled()
    assert root.handlers == before


def test_configure_if_enabled_activates_json_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packages.config import settings as _settings
    monkeypatch.setattr(_settings, "json_log_mode", "true")
    root = logging.getLogger()
    original_handlers = root.handlers[:]
    try:
        from packages.telemetry.json_logging import configure_if_enabled
        configure_if_enabled()
        assert any(isinstance(h.formatter, _JsonFormatter) for h in root.handlers)
    finally:
        for h in root.handlers[:]:
            root.removeHandler(h)
            h.close()
        for h in original_handlers:
            root.addHandler(h)


# ── is_json_log_mode property ────────────────────────────────────────────────


@pytest.mark.parametrize("value,expected", [
    ("true", True),
    ("1", True),
    ("yes", True),
    ("false", False),
    ("", False),
    ("0", False),
])
def test_is_json_log_mode_property(
    value: str, expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from packages.config import settings as _settings
    monkeypatch.setattr(_settings, "json_log_mode", value)
    assert _settings.is_json_log_mode is expected


# ── worker_main import with JSON_LOG_MODE on ─────────────────────────────────


def test_worker_main_imports_with_json_log_mode_on() -> None:
    env = dict(os.environ, TESTING="true", JSON_LOG_MODE="true")
    proc = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [sys.executable, "-c", "import worker_main; print('ok')"],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-800:]
    assert "ok" in proc.stdout
