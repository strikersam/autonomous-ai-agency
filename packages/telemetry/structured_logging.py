"""packages/telemetry/structured_logging.py — shared logging setup for all entry points.

Usage::

    from packages.telemetry.structured_logging import configure_logging
    configure_logging(level="INFO")           # text format (default)
    configure_logging(level="INFO", fmt="json")  # JSON lines
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone


_LOG_FORMAT = os.environ.get("LOG_FORMAT", "text").lower()


class _JsonFormatter(logging.Formatter):
    """Emit one JSON object per log line, UTC timestamp."""

    def format(self, record: logging.LogRecord) -> str:
        record.msg = record.getMessage()
        record.args = None
        payload: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(
    level: str = "INFO",
    fmt: str | None = None,
    extra_defaults: dict[str, str] | None = None,
) -> None:
    """Configure the root logger once; safe to call repeatedly (idempotent).

    Parameters
    ----------
    level:
        Log level string, e.g. ``"INFO"``, ``"DEBUG"``.
    fmt:
        ``"json"`` for newline-delimited JSON; anything else (or ``None``) uses
        the standard text format.  Defaults to the ``LOG_FORMAT`` env var
        (``"text"`` if unset).
    extra_defaults:
        Extra ``%``-style keys injected into every text-format record via
        ``Formatter`` *defaults* (e.g. ``{"worker": "[worker]"}``).  Ignored
        in JSON mode.
    """
    effective_fmt = fmt if fmt is not None else _LOG_FORMAT

    if effective_fmt == "json":
        handler = logging.StreamHandler()
        handler.setFormatter(_JsonFormatter())
    else:
        template = "%(asctime)s [%(levelname)s]"
        if extra_defaults:
            template += " " + " ".join(f"%({k})s" for k in extra_defaults)
        template += " %(message)s"
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter(template, defaults=extra_defaults or {})
        )

    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        handlers=[handler],
        force=True,
    )
