"""Self-heal runs, keeps a person's Brain config, and retries within one budget (2026-12-22)."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from packages.ai import brain_config as bc
from packages.ai import self_heal, watchdog
from tasks.dispatcher import _AUTO_RETRY_MAX
from tasks.models import Task, TaskStatus
from tasks.store import TaskStore


def _cfg(provider, by, at="2026-12-20T10:00:00Z"):
    return SimpleNamespace(primary_provider=provider, updated_by=by, updated_at=at)


@pytest.fixture()
def env(monkeypatch):
    wd, tasks = watchdog.BrainWatchdog(), TaskStore()
    state = SimpleNamespace(wd=wd, tasks=tasks, writes=[], cfg=_cfg("nvidia", "brain_watchdog"),
                            at_write=None, usable=1)

    class _Store:
        async def set_brain_config(self, patch, *, actor, skip_if=None):
            current = state.at_write or state.cfg
            if skip_if is not None and skip_if(current):
                return current
            state.writes.append(patch.primary_provider)
            state.cfg = _cfg(patch.primary_provider, actor)
            return state.cfg

    async def _get():
        return state.cfg

    async def _get_store():
        return _Store()

    monkeypatch.setattr(watchdog, "get_watchdog", lambda: wd)
    monkeypatch.setattr(watchdog, "_is_provider_actually_available", lambda p: p in {"nvidia", "groq"})
    monkeypatch.setattr("packages.ai.brain.get_brain_preference", lambda: "nvidia")
    monkeypatch.setattr(bc, "get_brain_config", _get)
    monkeypatch.setattr(bc, "get_brain_config_store", _get_store)
    monkeypatch.setattr("tasks.store.get_task_store", lambda: tasks)
    monkeypatch.setattr("services.brain_failover.brain_availability_summary",
                        lambda: {"total": 2, "usable": state.usable})
    return state


async def test_the_pass_actually_runs(env):
    """It returned "import failed" on every tick before."""
    summary = await self_heal.self_heal_brain_and_unblock_tasks()
    assert summary["brain_checked"] is True and summary["skipped_reason"] is None


@pytest.mark.parametrize("provider, failures", [("ollama", 0), ("tokenin", 0), ("groq", 0), ("nvidia", 9)])
async def test_a_persons_config_is_kept(env, provider, failures):
    env.cfg = _cfg(provider, "owner@example.com")
    env.wd._failure_counts[provider] = failures
    await self_heal.self_heal_brain_and_unblock_tasks()
    assert env.writes == []


async def test_a_persons_save_during_the_pass_is_kept(env):
    env.cfg, env.at_write = _cfg("tokenin", "brain_watchdog"), _cfg("tokenin", "owner@example.com")
    summary = await self_heal.self_heal_brain_and_unblock_tasks()
    assert env.writes == [] and summary["failover_persisted"] is None


async def test_a_platform_config_moves_off_a_provider_that_cannot_serve(env):
    env.cfg = _cfg("tokenin", "startup_migration")
    assert (await self_heal.self_heal_brain_and_unblock_tasks())["failover_persisted"] == "nvidia"
    env.wd._failure_counts["nvidia"] = 3
    assert (await self_heal.self_heal_brain_and_unblock_tasks())["failover_persisted"] == "groq"


async def test_a_long_provider_name_matches_its_failure_count(env, monkeypatch):
    """Failures are counted under "nvidia" while a record may say "nvidia-nim" (PR #963)."""
    env.cfg = _cfg("nvidia-nim", "brain_watchdog")
    counter = watchdog.BrainWatchdog(max_failures=99)  # only self-heal acts here
    monkeypatch.setattr(watchdog, "get_watchdog", lambda: counter)
    for _ in range(3):
        counter.record_failure("nvidia-nim")
    summary = await self_heal.self_heal_brain_and_unblock_tasks()
    assert (summary["active_provider"], summary["failover_persisted"]) == ("nvidia", "groq")


async def test_it_does_not_undo_the_watchdogs_failover(env):
    """The watchdog zeroes the failed provider's count, so NVIDIA looks healthy again."""
    env.cfg = _cfg("groq", "brain_watchdog")
    await self_heal.self_heal_brain_and_unblock_tasks()
    assert env.writes == []


async def _blocked(store, title, *, reason="No runtime available", retries=0, age=10 * 3600.0):
    task = await store.create(Task(owner_id="u", title=title, status=TaskStatus.BLOCKED,
                                   blocked_reason=reason, auto_retry_count=retries))
    task.updated_at = time.time() - age
    store._mem[task.task_id] = task.model_dump(mode="json")  # bypass update()'s touch()
    return task.task_id


async def test_only_eligible_tasks_are_requeued_and_the_budget_is_spent(env):
    spent = await _blocked(env.tasks, "spent", retries=_AUTO_RETRY_MAX)
    cooling = await _blocked(env.tasks, "cooling", age=10.0)
    human = await _blocked(env.tasks, "human", reason="Waiting for approval")
    ready = await _blocked(env.tasks, "ready", retries=2)
    summary = await self_heal.self_heal_brain_and_unblock_tasks()
    assert summary["tasks_unblocked"] == 1
    for task_id in (spent, cooling, human):
        assert (await env.tasks.get(task_id)).status is TaskStatus.BLOCKED
    task = await env.tasks.get(ready)
    assert (task.status, task.pending_agent_run, task.auto_retry_count) == (TaskStatus.TODO, True, 3)


async def test_requeues_are_limited_per_pass_and_wait_for_a_brain(env):
    for i in range(self_heal._MAX_UNBLOCK_PER_PASS + 2):
        await _blocked(env.tasks, f"t{i}")
    env.usable = 0
    assert (await self_heal.self_heal_brain_and_unblock_tasks())["tasks_unblocked"] == 0
    env.usable = 1
    summary = await self_heal.self_heal_brain_and_unblock_tasks()
    assert summary["tasks_unblocked"] == self_heal._MAX_UNBLOCK_PER_PASS


async def test_a_task_claimed_since_the_listing_is_left_alone(env, monkeypatch):
    task_id = await _blocked(env.tasks, "claimed")
    stale = await env.tasks.list_blocked(limit=10)
    task = await env.tasks.get(task_id)
    task.status = TaskStatus.IN_PROGRESS
    await env.tasks.update(task)

    async def _stale(**_):
        return stale

    monkeypatch.setattr(env.tasks, "list_blocked", _stale)
    assert (await self_heal.self_heal_brain_and_unblock_tasks())["tasks_unblocked"] == 0
    assert (await env.tasks.get(task_id)).status is TaskStatus.IN_PROGRESS
