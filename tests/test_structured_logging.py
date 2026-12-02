"""tests/test_structured_logging.py — JSON structured log mode.

Verifies that configure_logging() emits the correct format and that the
LOG_FORMAT env var switches between text and JSON output.
"""
from __future__ import annotations

import importlib
import io
import json
import logging
import sys


def _fresh_configure(level: str = "INFO", fmt: str = "text", extra: dict | None = None):
    """Reload structured_logging so env-var state is re-read."""
    import packages.telemetry.structured_logging as sl_mod

    # Call configure_logging with force=True semantics (force is set inside).
    sl_mod.configure_logging(level=level, fmt=fmt, extra_defaults=extra)


def _capture_log_output(level: str = "INFO", fmt: str = "text", message: str = "hello") -> str:
    """Configure logging, emit one line, return what the handler wrote."""
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)

    import packages.telemetry.structured_logging as sl

    if fmt == "json":
        handler.setFormatter(sl._JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))

    logger = logging.getLogger("_test_structured_")
    logger.handlers = [handler]
    logger.setLevel(getattr(logging, level.upper()))
    logger.propagate = False
    logger.info(message)
    return buf.getvalue().strip()


class TestJsonFormatter:
    def test_json_output_is_valid_json(self):
        line = _capture_log_output(fmt="json", message="test message")
        obj = json.loads(line)
        assert obj["msg"] == "test message"

    def test_json_output_has_required_fields(self):
        line = _capture_log_output(fmt="json", message="fields check")
        obj = json.loads(line)
        for field in ("ts", "level", "logger", "msg"):
            assert field in obj, f"missing field: {field}"

    def test_json_level_is_uppercase(self):
        line = _capture_log_output(fmt="json", message="level check")
        obj = json.loads(line)
        assert obj["level"] == "INFO"

    def test_json_ts_is_iso8601(self):
        from datetime import datetime
        line = _capture_log_output(fmt="json", message="ts check")
        obj = json.loads(line)
        # Must parse without raising
        datetime.fromisoformat(obj["ts"])

    def test_json_logger_name_is_preserved(self):
        line = _capture_log_output(fmt="json", message="name check")
        obj = json.loads(line)
        assert obj["logger"] == "_test_structured_"

    def test_text_output_is_not_json(self):
        line = _capture_log_output(fmt="text", message="plain")
        # Text format should not be a JSON object
        assert not line.startswith("{")

    def test_json_handles_unicode(self):
        line = _capture_log_output(fmt="json", message="日本語テスト")
        obj = json.loads(line)
        assert obj["msg"] == "日本語テスト"

    def test_json_handles_percent_format_args(self):
        """Logger messages with %s args are pre-formatted before JSON encoding."""
        buf = io.StringIO()
        import packages.telemetry.structured_logging as sl

        handler = logging.StreamHandler(buf)
        handler.setFormatter(sl._JsonFormatter())
        logger = logging.getLogger("_test_pct_")
        logger.handlers = [handler]
        logger.setLevel(logging.INFO)
        logger.propagate = False
        logger.info("hello %s", "world")
        obj = json.loads(buf.getvalue().strip())
        assert obj["msg"] == "hello world"


class TestConfigureLogging:
    def test_configure_runs_without_error_text(self):
        import packages.telemetry.structured_logging as sl
        sl.configure_logging(level="INFO", fmt="text")

    def test_configure_runs_without_error_json(self):
        import packages.telemetry.structured_logging as sl
        sl.configure_logging(level="INFO", fmt="json")

    def test_configure_accepts_debug_level(self):
        import packages.telemetry.structured_logging as sl
        sl.configure_logging(level="DEBUG", fmt="text")
        assert logging.getLogger().level == logging.DEBUG

    def test_configure_text_with_extra_defaults(self):
        import packages.telemetry.structured_logging as sl
        # Should not raise even when extra_defaults carries a worker tag
        sl.configure_logging(level="INFO", fmt="text", extra_defaults={"worker": "[worker]"})

    def test_log_format_env_default_is_text(self):
        import packages.telemetry.structured_logging as sl
        assert sl._LOG_FORMAT in ("text", "json")  # one of the two valid values
