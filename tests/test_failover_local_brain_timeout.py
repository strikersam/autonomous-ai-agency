"""The operator's home PC gets a call timeout that fits a queued local request.

Regression (2026-12-14): every brain call had the 120 s default. The home PC
answers one request at a time and reads ~20k-token prompts at ~470 tokens/s, so
a call queued behind another passed 120 s and the cloud hung up (recorded as
``network_error``) while the PC went on to finish the answer for nobody.
"""
from __future__ import annotations

import httpx
import pytest

from packages.ai import failover_client as fc


class _Clock:
    """An AsyncClient stand-in that records its timeout and times out."""

    seen: list[httpx.Timeout] = []

    def __init__(self, *args, timeout=None, **kwargs):
        _Clock.seen.append(timeout)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, *args, **kwargs):
        raise httpx.ReadTimeout("no answer in time")

    async def _send_single_request(self, request):  # wrapped by the Bedrock guard
        raise httpx.ReadTimeout("no answer in time")


@pytest.fixture()
def _manager(monkeypatch):
    from services import brain_failover as bf

    monkeypatch.setattr(
        "services.operator_brain_provider.operator_local_brain",
        lambda: {"provider_id": "ollama-local", "name": "Home PC",
                 "base_url": "https://pc.example/v1", "api_key": "test-key",
                 "default_model": "qwen3.6:35b-a3b"},
    )
    monkeypatch.setenv("NVIDIA_API_KEY", "test-nv-key")
    monkeypatch.setattr(bf, "disabled_providers", lambda force=False: {})
    monkeypatch.setattr(fc.httpx, "AsyncClient", _Clock)
    _Clock.seen = []
    return bf.BrainFailoverManager()


def _provider(fm, provider_id):
    return next(p for p in fm.get_providers() if p.id == provider_id)


async def test_home_pc_call_waits_long_enough_for_a_queued_request(_manager):
    budget = fc._Budget(6, 180.0)
    result, error = await fc._try_provider(
        _provider(_manager, "ollama"), {"model": "qwen3.6:35b-a3b", "messages": []},
        _manager, [], 120.0, budget,
    )
    assert result is None and "network error" in error
    assert _Clock.seen[0].read == fc._LOCAL_BRAIN_TIMEOUT_SEC >= 300


async def test_home_pc_keeps_a_shorter_timeout_the_caller_chose(_manager):
    """The direct chat asks for 20 s inside a 120 s limit; 300 s would starve its cloud fallback."""
    await fc._try_provider(
        _provider(_manager, "ollama"), {"model": "qwen3.6:35b-a3b", "messages": []},
        _manager, [], 20.0, fc._Budget(6, 180.0),
    )
    assert _Clock.seen[0].read == 20.0


async def test_home_pc_keeps_a_longer_timeout_the_operator_set(_manager):
    """The Brain card allows up to 600 s; a slow home model must not be cut to 300."""
    await fc._try_provider(
        _provider(_manager, "ollama"), {"model": "qwen3.6:35b-a3b", "messages": []},
        _manager, [], 600.0, fc._Budget(6, 180.0),
    )
    assert _Clock.seen[0].read == 600.0


async def test_the_walk_gets_back_the_time_the_home_pc_took(_manager, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(fc.time, "perf_counter", lambda: now[0])

    class _Slow(_Clock):
        async def post(self, *args, **kwargs):
            now[0] += 250.0
            raise httpx.ReadTimeout("no answer in time")

    monkeypatch.setattr(fc.httpx, "AsyncClient", _Slow)
    budget = fc._Budget(6, 180.0)
    await fc._try_provider(
        _provider(_manager, "ollama"), {"model": "qwen3.6:35b-a3b", "messages": []},
        _manager, [], 120.0, budget,
    )
    assert budget._deadline == 180.0 + 250.0


async def test_cloud_call_keeps_the_callers_timeout(_manager):
    result, _ = await fc._try_provider(
        _provider(_manager, "nvidia"), {"model": "m", "messages": []},
        _manager, [], 120.0, fc._Budget(6, 180.0),
    )
    assert result is None
    assert _Clock.seen[0].read == 120.0


def test_time_spent_on_the_home_pc_is_given_back_to_the_budget(monkeypatch):
    """A long local call must not leave the cloud fallback no time at all."""
    now = [1000.0]
    monkeypatch.setattr(fc.time, "monotonic", lambda: now[0])
    budget = fc._Budget(6, 180.0)
    now[0] += 250.0  # the PC took 250 s, then failed
    assert budget.spent()
    budget.grant(250.0)
    assert not budget.spent()


def test_time_given_back_is_capped_per_walk():
    """Three slow local attempts must not stretch one walk without bound."""
    budget = fc._Budget(6, 180.0)
    for _ in range(3):
        budget.grant(290.0)
    assert budget._deadline == 180.0 + fc._LOCAL_BRAIN_TIMEOUT_SEC
