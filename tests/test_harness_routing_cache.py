"""Regression tests for the harness-profile cache in router/harness_routing.py.

``HarnessProfile.defaults()`` assigned ``_cached_profiles_key`` without declaring
it global, so the name was local to the function: the first call built the
profiles and the second call raised ``UnboundLocalError`` reading the key.
"""

from __future__ import annotations

import pytest

from router import harness_routing
from router.harness_routing import Harness, HarnessProfile, harness_context_limit, route_for_harness


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness_routing, "_cached_profiles", None)
    monkeypatch.setattr(harness_routing, "_cached_profiles_key", "")
    monkeypatch.setattr(harness_routing, "_HARNESS_ROUTING_ENABLED", True)


def test_defaults_can_be_called_twice() -> None:
    first = HarnessProfile.defaults()
    second = HarnessProfile.defaults()
    assert second is first


def test_route_for_harness_survives_repeat_calls() -> None:
    first = route_for_harness(Harness.CURSOR, task_category="fast_response")
    second = route_for_harness(Harness.CURSOR, task_category="fast_response")
    assert first is not None
    assert second == first
    assert harness_context_limit(Harness.CLAUDE_CODE) == 32768


def test_cache_rebuilds_when_nvidia_key_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.delenv("NVidiaApiKey", raising=False)
    local = HarnessProfile.defaults()
    assert local[Harness.AIDER].preferred_coder == "qwen3-coder:30b"

    monkeypatch.setenv("NVIDIA_API_KEY", "test-placeholder")
    cloud = HarnessProfile.defaults()
    assert cloud is not local
    assert cloud[Harness.AIDER].preferred_coder == "meta/llama-3.3-70b-instruct"
