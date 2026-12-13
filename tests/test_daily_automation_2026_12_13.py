"""Regression tests for daily automation 2026-12-13.

Changes:
1. cost_tracker.py extracted price tables into price_tables.py (rule 28 — 800 line limit).
2. proxy.py check_rate_limit raises 429 with a Retry-After header.
3. token_quota.rate_limit_headers adds X-RateLimit-Reset-Tokens.
"""
from __future__ import annotations

import math
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from packages.gateway import token_quota

ROOT = Path(__file__).resolve().parents[1]

T0 = 1_700_000_040.0  # exactly on a UTC minute boundary (same as test_gateway_token_quota)


@pytest.fixture
def tq_clock(monkeypatch):
    state = {"now": T0}
    monkeypatch.setattr(token_quota, "_now", lambda: state["now"])
    token_quota.reset()
    yield state
    token_quota.reset()


# ── cost_tracker extraction ────────────────────────────────────────────────────

class TestCostTrackerRule28:
    def test_cost_tracker_under_800_lines(self):
        lines = len((ROOT / "packages/ai/cost_tracker.py").read_text().splitlines())
        assert lines < 800, f"cost_tracker.py has {lines} lines (rule 28 limit: 800)"

    def test_price_tables_exists_and_under_800_lines(self):
        path = ROOT / "packages/ai/price_tables.py"
        assert path.exists(), "price_tables.py not found"
        lines = len(path.read_text().splitlines())
        assert lines < 800, f"price_tables.py has {lines} lines (rule 28 limit: 800)"

    def test_cost_tracker_imports_from_price_tables(self):
        import packages.ai.cost_tracker as ct
        from packages.ai.price_tables import _DEFAULT_COST_TABLE
        assert ct._DEFAULT_COST_TABLE is _DEFAULT_COST_TABLE

    def test_cache_write_extra_accepted(self):
        import packages.ai.cost_tracker as ct
        base = ct.cost_for_tokens("claude-sonnet-5-5", 1_000_000, 0, cache_write_extra=0.0)
        with_extra = ct.cost_for_tokens("claude-sonnet-5-5", 1_000_000, 0, cache_write_extra=100_000.0)
        assert with_extra > base


# ── proxy.py Retry-After ───────────────────────────────────────────────────────

class TestProxyRetryAfterHeader:
    def test_check_rate_limit_raises_with_retry_after(self):
        """429 raised by check_rate_limit must carry Retry-After."""
        import asyncio
        import proxy as px

        # Isolate: patch the shared bucket state
        with patch.dict(px._rate_buckets, {}, clear=True), \
             patch.object(px, "_rate_bucket_keys", set()):
            # Fill the bucket to exactly the limit
            fake_now = time.time()
            px._rate_buckets["test_key"] = [fake_now - i for i in range(px.RATE_LIMIT_RPM)]
            px._rate_bucket_keys.add("test_key")
            with pytest.raises(Exception) as exc_info:
                asyncio.run(px.check_rate_limit("test_key"))
            # FastAPI HTTPException carries headers dict
            exc = exc_info.value
            assert exc.status_code == 429
            assert "Retry-After" in (exc.headers or {}), "Missing Retry-After header on 429"
            retry_after = int(exc.headers["Retry-After"])
            assert 1 <= retry_after <= 61, f"Retry-After={retry_after} out of expected range"


# ── token_quota X-RateLimit-Reset-Tokens ──────────────────────────────────────

class TestTokenQuotaResetHeader:
    def test_reset_tokens_present_in_headers(self, tq_clock, monkeypatch):
        monkeypatch.setenv("GATEWAY_TOKENS_PER_MINUTE", "100")
        token_quota.record("c1", 50)
        headers = token_quota.rate_limit_headers("c1")
        assert "X-RateLimit-Reset-Tokens" in headers, \
            "X-RateLimit-Reset-Tokens header missing from rate_limit_headers"
        reset_secs = int(headers["X-RateLimit-Reset-Tokens"])
        assert 0 <= reset_secs <= 60, f"Reset-Tokens={reset_secs} outside [0, 60] for minute window at T0"

    def test_reset_tokens_at_minute_boundary(self, tq_clock, monkeypatch):
        """T0 is on a minute boundary → reset in exactly 60 s."""
        monkeypatch.setenv("GATEWAY_TOKENS_PER_MINUTE", "100")
        token_quota.record("c1", 50)
        headers = token_quota.rate_limit_headers("c1")
        assert headers["X-RateLimit-Reset-Tokens"] == "60"

    def test_reset_tokens_decreases_as_time_passes(self, tq_clock, monkeypatch):
        monkeypatch.setenv("GATEWAY_TOKENS_PER_MINUTE", "100")
        token_quota.record("c1", 50)
        t0_reset = int(token_quota.rate_limit_headers("c1")["X-RateLimit-Reset-Tokens"])
        tq_clock["now"] = T0 + 10
        t10_reset = int(token_quota.rate_limit_headers("c1")["X-RateLimit-Reset-Tokens"])
        assert t10_reset < t0_reset

    def test_no_header_when_no_limits_configured(self, tq_clock, monkeypatch):
        monkeypatch.delenv("GATEWAY_TOKENS_PER_MINUTE", raising=False)
        monkeypatch.delenv("GATEWAY_TOKENS_PER_DAY", raising=False)
        token_quota.record("c1", 100)
        assert token_quota.rate_limit_headers("c1") == {}
