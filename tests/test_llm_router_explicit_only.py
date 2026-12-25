"""A model at priority 99 is never tried before its provider's other models.

2026-12-24: the old NVIDIA and OpenRouter default answers HTTP 404. It stays
declared at priority 99, but most strategies break ties by id, and its id sorts
before the replacement's, so the gateway still called it first.
"""
from __future__ import annotations

import pytest

import packages.llm.router as router_mod
from packages.llm.router import LLMRouter
from packages.llm.strategies import strategy_names
from packages.llm.types import LLMRequest

DEAD = "nvidia/nemotron-3-ultra-550b-a55b"
PAIRS = {
    "nvidia": (DEAD, "nvidia/nemotron-3.5-super-vl-120b-a12b"),
    "openrouter": (f"{DEAD}:free", "nvidia/nemotron-3.5-super-vl:free"),
}


@pytest.fixture
def router(monkeypatch: pytest.MonkeyPatch) -> LLMRouter:
    monkeypatch.setenv("NVIDIA_API_KEY", "test")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setattr(router_mod, "disabled_provider_ids", lambda: frozenset())
    return LLMRouter()


def _order(router: LLMRouter, provider: str, **kwargs) -> list[str]:
    request = LLMRequest(messages=[{"role": "user", "content": "hi"}],
                         providers=[provider], **kwargs)
    return [c.model.id for c in router._candidates(request)]


@pytest.mark.parametrize("strategy", sorted(strategy_names()))
@pytest.mark.parametrize("provider", sorted(PAIRS))
def test_the_dead_default_never_comes_first(router, provider, strategy) -> None:
    dead, live = PAIRS[provider]
    router._config.routing.max_models_per_provider = 50
    order = _order(router, provider, strategy=strategy)
    assert live in order
    assert dead not in order or order.index(live) < order.index(dead), order


@pytest.mark.parametrize("agent", [None, "planner", "executor", "verifier", "telegram"])
def test_nvidia_leads_with_a_live_model_for_every_agent(router, agent) -> None:
    order = _order(router, "nvidia", agent=agent)
    assert order and order[0] != DEAD, order


def test_a_caller_who_names_an_explicit_only_model_gets_it_first(router) -> None:
    assert _order(router, "nvidia", model=DEAD)[0] == DEAD
