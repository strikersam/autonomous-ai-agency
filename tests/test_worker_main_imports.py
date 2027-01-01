"""worker_main.py must import (2026-11-27).

Its module-level ``logging.basicConfig(..., defaults=...)`` raised ``ValueError:
Unrecognised argument(s): defaults`` (``defaults`` is a ``Formatter`` argument), so the
background worker could never start on any Python. Run in a fresh interpreter: under
pytest the root logger already has handlers, which makes ``basicConfig`` a no-op and
hides the error.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_the_worker_module_imports_in_a_fresh_interpreter() -> None:
    env = dict(os.environ, TESTING="true")
    proc = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [sys.executable, "-c", "import worker_main; print('ok')"],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-800:]
    assert "ok" in proc.stdout


def test_the_worker_log_line_carries_the_default_worker_tag() -> None:
    env = dict(os.environ, TESTING="true")
    code = (
        "import logging, sys, worker_main\n"
        "logging.getLogger('worker').info('hello')\n"
    )
    proc = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [sys.executable, "-c", code],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-800:]
    assert "[worker] hello" in proc.stderr


def test_the_worker_connects_its_stores_and_keeps_one_scheduler(tmp_path) -> None:
    """Outside tests it stopped at once: "TaskStore cannot start without a persistent backend"."""
    env = {k: v for k, v in os.environ.items() if k != "TESTING"}
    env.update(STORAGE_BACKEND="sqlite", SQLITE_DB_PATH=str(tmp_path / "w.db"), JWT_SECRET="x" * 40,
               EGRESS_METER_ENABLED="false")
    code = (
        "import worker_main\n"
        "scheduler, store = worker_main._connect()\n"
        "import backend.server\n"  # agents' code imports it later; it must not replace anything
        "from agents.store import get_agent_store\n"
        "from packages.scheduler.scheduler import get_scheduler\n"
        "from tasks.store import get_task_store\n"
        "assert store._db is not None and get_task_store() is store\n"
        "assert get_agent_store()._db is not None\n"
        "assert get_scheduler() is scheduler\n"
        "print('wired')\n"
    )
    proc = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [sys.executable, "-c", code],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-800:]
    assert "wired" in proc.stdout
