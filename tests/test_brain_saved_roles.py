"""The operator's saved role models win at any cache age.

Regression: ``resolve_role_model_sync`` honoured the saved BrainConfig only
while the in-process cache was under five seconds old. Nothing refreshes it
between agent calls, so the agent loop's planner/executor/verifier/judge fell
through to ``AGENT_<ROLE>_MODEL`` and the operator's Brain settings were
ignored (the home PC kept getting asked for an old model).
"""
from __future__ import annotations

import asyncio
import time

import packages.ai.brain_config as mod
from packages.ai.brain_config import (
    BrainConfig,
    BrainConfigStore,
    resolve_component_model,
    resolve_role_model_sync,
)

_SAVED = "qwen4:35b-a3b-q4_K_M"


def test_ollama_brain_preset_uses_qwen4_executor_and_distinct_judge():
    from packages.ai.brain_config import PROVIDER_CANDIDATES, PROVIDER_PRESETS

    assert PROVIDER_PRESETS["ollama"]["executor"] == _SAVED
    assert PROVIDER_PRESETS["ollama"]["judge"] != _SAVED
    assert PROVIDER_CANDIDATES["ollama"][0] == _SAVED


def test_agent_role_model_is_seeded_into_heuristic_router(monkeypatch):
    from types import SimpleNamespace

    import agent.loop as loop

    calls = []

    class Router:
        def route(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(resolved_model=kwargs["requested_model"])

    monkeypatch.setattr(loop, "get_router", lambda: Router())
    monkeypatch.setattr(loop, "_resolve_role_model", lambda role: f"saved-{role}")

    model, _decision = loop._route_role_model("executor", None, "agent_execute")

    assert model == "saved-executor"
    assert calls[0]["requested_model"] == "saved-executor"
    assert calls[0]["override_model"] is None


def test_explicit_model_still_overrides_saved_role_model(monkeypatch):
    from types import SimpleNamespace

    import agent.loop as loop

    calls = []

    class Router:
        def route(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(resolved_model="routed")

    monkeypatch.setattr(loop, "get_router", lambda: Router())
    monkeypatch.setattr(loop, "_resolve_role_model", lambda role: f"saved-{role}")

    model, _decision = loop._route_role_model("executor", "explicit-model", "agent_execute")

    assert model == "explicit-model"
    assert calls[0]["override_model"] == "explicit-model"


def _store(age_s: float, monkeypatch, primary: str = "ollama",
           updated_at: str = "2026-12-19T13:22:14Z") -> BrainConfigStore:
    store = BrainConfigStore()
    store._cache = BrainConfig(
        primary_provider=primary, planner_model=_SAVED, executor_model=_SAVED,
        verifier_model=_SAVED, judge_model=_SAVED, updated_at=updated_at,
    )
    store._cache_at = time.monotonic() - age_s
    monkeypatch.setattr(mod, "_store", store)
    return store


def test_a_stale_cache_still_gives_the_saved_role_model(monkeypatch):
    monkeypatch.setenv("AGENT_EXECUTOR_MODEL", "qwen3.6:35b-a3b")
    monkeypatch.setenv("AGENT_PLANNER_MODEL", "qwen3.6:35b-a3b")
    _store(600, monkeypatch)
    for role in ("planner", "executor", "verifier", "judge"):
        assert resolve_role_model_sync(role) == _SAVED


def test_a_cold_cache_still_falls_back_to_the_env(monkeypatch):
    monkeypatch.setenv("AGENT_EXECUTOR_MODEL", "env-executor")
    store = BrainConfigStore()
    monkeypatch.setattr(mod, "_store", store)
    assert resolve_role_model_sync("executor") == "env-executor"


def test_a_per_call_request_still_wins(monkeypatch):
    _store(600, monkeypatch)
    assert resolve_role_model_sync("executor", "explicit") == "explicit"


def test_component_resolver_uses_a_stale_saved_model_for_the_active_provider(monkeypatch):
    _store(600, monkeypatch)
    assert resolve_component_model(component="t", role="planner", provider="ollama") == _SAVED
    assert resolve_component_model(component="t", role="planner") == _SAVED


def test_component_resolver_ignores_saved_models_of_another_provider(monkeypatch):
    _store(600, monkeypatch)
    got = resolve_component_model(component="t", role="planner", provider="nvidia")
    assert got != _SAVED


def test_a_stale_read_in_a_running_loop_schedules_one_refresh(monkeypatch):
    store = _store(600, monkeypatch)
    calls: list[int] = []

    async def fake_refresh():
        calls.append(1)
        store._cache_at = time.monotonic()
        return store._cache

    monkeypatch.setattr(store, "get_brain_config", fake_refresh)

    async def run() -> None:
        assert resolve_role_model_sync("executor") == _SAVED
        assert resolve_role_model_sync("planner") == _SAVED  # one refresh in flight
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    asyncio.run(run())
    assert calls == [1]


def test_a_fresh_read_schedules_no_refresh(monkeypatch):
    store = _store(0, monkeypatch)
    calls: list[int] = []

    async def fake_refresh():
        calls.append(1)
        return store._cache

    monkeypatch.setattr(store, "get_brain_config", fake_refresh)

    async def run() -> None:
        assert resolve_role_model_sync("executor") == _SAVED
        await asyncio.sleep(0)

    asyncio.run(run())
    assert calls == []


def test_a_stale_unsaved_preset_does_not_override_the_env(monkeypatch):
    """No saved config: the cache holds a synthesized preset; env-only deploys are unchanged."""
    monkeypatch.setenv("AGENT_EXECUTOR_MODEL", "env-executor")
    _store(600, monkeypatch, updated_at="")
    assert resolve_role_model_sync("executor") == "env-executor"


def test_a_fresh_unsaved_preset_still_wins_as_before(monkeypatch):
    monkeypatch.setenv("AGENT_EXECUTOR_MODEL", "env-executor")
    _store(0, monkeypatch, updated_at="")
    assert resolve_role_model_sync("executor") == "env-executor"


def test_unsaved_background_refresh_keeps_env_precedence_but_saved_refresh_is_adopted(monkeypatch):
    monkeypatch.setenv("AGENT_EXECUTOR_MODEL", "env-executor")
    store = _store(600, monkeypatch, updated_at="")

    async def refresh_unsaved():
        store._cache_at = time.monotonic()
        return store._cache

    monkeypatch.setattr(store, "get_brain_config", refresh_unsaved)

    async def run() -> None:
        assert resolve_role_model_sync("executor") == "env-executor"
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert resolve_role_model_sync("executor") == "env-executor"
        store._cache = store._cache.model_copy(update={
            "executor_model": _SAVED,
            "updated_at": "2026-12-19T13:22:14Z",
        })
        assert resolve_role_model_sync("executor") == _SAVED

    asyncio.run(run())


def test_a_failed_refresh_is_retried_and_its_error_read(monkeypatch, caplog):
    store = _store(600, monkeypatch)
    calls: list[int] = []

    async def failing():
        calls.append(1)
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "get_brain_config", failing)

    async def run() -> None:
        for _ in range(2):
            assert resolve_role_model_sync("executor") == _SAVED
            await asyncio.sleep(0)
            await asyncio.sleep(0)

    asyncio.run(run())
    assert calls == [1, 1]
    assert "never retrieved" not in caplog.text


def test_a_refresh_left_on_a_closed_loop_does_not_block_later_ones(monkeypatch):
    from packages.ai import brain_saved_roles

    store = _store(600, monkeypatch)
    calls: list[int] = []

    async def slow():
        calls.append(1)
        await asyncio.sleep(3600)

    monkeypatch.setattr(store, "get_brain_config", slow)
    old = asyncio.new_event_loop()

    async def first() -> None:
        resolve_role_model_sync("executor")
        await asyncio.sleep(0)

    old.run_until_complete(first())
    old.close()  # the refresh task is still pending on a closed loop

    async def second() -> None:
        resolve_role_model_sync("executor")
        await asyncio.sleep(0)
        for t in list(brain_saved_roles._refreshes):
            t.cancel()

    asyncio.run(second())
    assert calls == [1, 1]
