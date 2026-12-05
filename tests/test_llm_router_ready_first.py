"""Regression: providers that cannot be called now must not use up the breadth cap.

Production 2026-12-05 logged "exhausted after 0 attempt(s); skipped without a
call: groq (keys cooling ...); google (keys cooling ...); nvidia (breaker open)"
on every planner call. The chain was capped at its first N providers before
anyone checked which of them could take a call, so the cooled ones filled the
slots and a provider that would have answered was cut off.
"""
from __future__ import annotations

from collections.abc import Iterator

import pytest

import packages.llm.router as router_mod
from packages.llm.health import get_tracker
from packages.llm.keys import get_ring, resolve_keys
from packages.llm.router import LLMRouter
from packages.llm.types import LLMRequest

_KEYS = {
    "CEREBRAS_API_KEY": "test-cerebras",
    "GEMINI_API_KEY": "test-gemini",
    "GROQ_API_KEY": "test-groq",
    "NVIDIA_API_KEY": "test-nvidia",
    "OPENROUTER_API_KEY": "test-openrouter",
    "SILICONFLOW_API_KEY": "test-siliconflow",
    "MISTRAL_API_KEY": "test-mistral",
}


@pytest.fixture
def router(monkeypatch: pytest.MonkeyPatch) -> Iterator[LLMRouter]:
    import os
    import re

    # Rotation keys (GROQ_API_KEY_2 ...) in the ambient env would keep a
    # "cooled" provider ready; drop every key var for these providers.
    prefixes = tuple(name.rsplit("_API_KEY", 1)[0] for name in _KEYS) + ("GOOGLE",)
    for name in list(os.environ):
        if re.match(r"^(%s)_API_KEY" % "|".join(prefixes), name):
            monkeypatch.delenv(name, raising=False)
    for key, value in _KEYS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(router_mod, "disabled_provider_ids", lambda: frozenset())
    get_tracker().reset()
    get_ring().reset()
    yield LLMRouter()
    get_tracker().reset()
    get_ring().reset()


def _providers(router: LLMRouter) -> list[str]:
    request = LLMRequest(messages=[{"role": "user", "content": "hi"}])
    return list(dict.fromkeys(c.provider.id for c in router._candidates(request)))


def test_blocked_providers_yield_their_slots(router: LLMRouter) -> None:
    cap = router.config.routing.max_providers_per_request
    before = _providers(router)
    assert len(before) == cap, "test needs more ready providers than the cap"
    blocked = before[:3]
    for provider_id in blocked[:2]:
        get_tracker().force_open(provider_id, 600)
    key = _KEYS_FOR(blocked[2])
    get_ring().acquire(blocked[2], [key])
    get_ring().record_rate_limit(blocked[2], key, retry_after=600)
    keys = resolve_keys(router.providers[blocked[2]].config.key_env)
    assert keys == [key]
    assert get_ring().all_cooling(blocked[2], keys)

    after = _providers(router)
    assert len(after) == cap
    assert after[: cap - 3] == before[3:cap], after
    assert not set(after[: cap - 3]) & set(blocked)
    assert [p for p in after if p not in before], "a provider beyond the old cap must get a slot"


def _KEYS_FOR(provider_id: str) -> str:  # noqa: N802 - mirrors the constant above
    env = {"google": "GEMINI_API_KEY"}.get(provider_id, f"{provider_id.upper()}_API_KEY")
    return _KEYS[env]
