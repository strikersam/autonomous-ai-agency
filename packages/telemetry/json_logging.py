"""packages/telemetry/json_logging.py — structured JSON log output.

When ``JSON_LOG_MODE=true`` is set, every log record is emitted as a single
JSON line with the fields below, which cloud log-aggregators (Datadog, Loki,
Cloud Logging) ingest without a custom parser:

    {"ts": "2026-12-03T09:00:00+00:00", "level": "INFO",
     "logger": "qwen-proxy", "msg": "...", "source": "proxy.py:300"}

An exception adds an ``"exc"`` field with the formatted traceback.

Usage in an entry-point script::

    from packages.telemetry.json_logging import configure_if_enabled
    configure_if_enabled(level=logging.INFO)   # checks JSON_LOG_MODE

Calling it *after* ``logging.basicConfig`` is safe — it clears and replaces
all root-logger handlers.
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone


class _JsonFormatter(logging.Formatter):
    """Emit each log record as a single JSON line.

    Fields: ts (ISO 8601 UTC), level, logger, msg, source (file:lineno).
    Exceptions add exc (formatted traceback string).
    """

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "source": f"{record.filename}:{record.lineno}",
        }
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


def configure_json_logging(level: int = logging.INFO) -> None:
    """Replace root logger handlers with a single JSON formatter.

    Safe to call after ``logging.basicConfig`` — clears all existing handlers
    before adding its own, so the caller never ends up with duplicate output.
    """
    root = logging.getLogger()
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        handler.close()
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(_JsonFormatter())
    root.setLevel(level)
    root.addHandler(stream_handler)


def configure_if_enabled(level: int = logging.INFO) -> None:
    """Call ``configure_json_logging`` when ``JSON_LOG_MODE`` is set.

    Reads ``settings.is_json_log_mode`` so the check goes through the config
    module (rule 5).  No-ops when the setting is off.
    """
    try:
        from packages.config import settings as _settings
        if not _settings.is_json_log_mode:
            return
    except Exception:  # pragma: no cover — if settings fails, don't block boot
        return
    configure_json_logging(level)
