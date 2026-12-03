"""The real MongoDB contract must fail, not skip, when MONGO_URL is set but unreachable."""
from __future__ import annotations

import os
import subprocess  # nosec B404 - list form, fixed arguments
import sys
from pathlib import Path

_TARGET = Path(__file__).with_name("test_runs_mongo_backend.py")


def _run(url: str | None, skip_db: bool = False) -> str:
    # SKIP_DB_TESTS is the explicit local opt-out (the pre-push hook sets it when no
    # MongoDB answers); the contract below is checked without it, as CI runs. The parent's
    # PYTEST_ADDOPTS (e.g. a -k filter) would deselect the child's tests, so drop it too.
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("MONGO_URL", "SKIP_DB_TESTS", "PYTEST_ADDOPTS")
    }
    env["TESTING"] = "true"
    if url:
        env["MONGO_URL"] = url
    if skip_db:
        env["SKIP_DB_TESTS"] = "1"
    proc = subprocess.run(  # nosec B603 - fixed argv, no shell
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(_TARGET)],
        env=env, capture_output=True, text=True, timeout=300, cwd=str(_TARGET.parent.parent),
        check=False)
    return proc.stdout + proc.stderr


def test_unreachable_mongo_url_fails_the_contract_tests():
    out = _run("mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=300")
    assert ("error" in out or "failed" in out) and "skipped" not in out, out[-800:]


def test_unset_mongo_url_skips_the_contract_tests():
    out = _run(None)
    assert "skipped" in out and "failed" not in out and "error" not in out, out[-800:]


def test_skip_db_tests_opts_out_even_with_an_unreachable_mongo_url():
    out = _run("mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=300", skip_db=True)
    assert "skipped" in out and "failed" not in out and "error" not in out, out[-800:]
