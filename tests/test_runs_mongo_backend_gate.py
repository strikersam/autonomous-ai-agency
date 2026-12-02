"""The real MongoDB contract must fail, not skip, when MONGO_URL is set but unreachable."""
from __future__ import annotations

import os
import subprocess  # nosec B404 - list form, fixed arguments
import sys
from pathlib import Path

_TARGET = Path(__file__).with_name("test_runs_mongo_backend.py")


def _run(url: str | None) -> str:
    env = {k: v for k, v in os.environ.items() if k != "MONGO_URL"}
    env["TESTING"] = "true"
    if url:
        env["MONGO_URL"] = url
    proc = subprocess.run(  # nosec B603 - fixed argv, no shell
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(_TARGET)],
        env=env, capture_output=True, text=True, timeout=300, cwd=str(_TARGET.parent.parent))
    return proc.stdout + proc.stderr


def test_unreachable_mongo_url_fails_the_contract_tests():
    out = _run("mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=300")
    assert ("error" in out or "failed" in out) and "skipped" not in out, out[-800:]


def test_unset_mongo_url_skips_the_contract_tests():
    out = _run(None)
    assert "skipped" in out and "failed" not in out and "error" not in out, out[-800:]
