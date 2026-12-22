"""packages/ai/self_heal.py — bounded self-healing of the brain config and blocked tasks.

Runs on every ``/api/scheduler/tick`` (about once a minute) and from the admin
endpoint ``POST /api/scheduler/self-heal``. Each pass:

1. Moves a Brain config *the platform saved* off a provider that has no key or
   keeps failing. A config a person saved is never changed: per-call failover
   already routes around a failing provider.
2. Re-queues tasks blocked because no runtime or brain was available, once a
   provider can answer again. It spends the dispatcher's own retry budget and
   cooldown, so the two together never exceed ``TASK_AUTO_RETRY_MAX``. The
   dispatcher only looks at the few longest-blocked tasks per pass, so tasks
   behind ones that used up their budget were never reached.

Until 2026-12-22 a wrong import made every pass return before doing anything.
"""
from __future__ import annotations

import logging
import time
from typing import Any

log = logging.getLogger("qwen-proxy")

_ACTOR = "self_heal"
_FAILURE_THRESHOLD = 3
_BLOCKED_SCAN_LIMIT = 200
# A recovered brain is easily rate-limited again: release a few tasks at a time.
_MAX_UNBLOCK_PER_PASS = 3
_OUTAGE_WORDS = ("runtime", "brain", "no llm", "unavailable")


def _usable(provider: str) -> bool:
    """Whether *provider* is configured and not failing repeatedly."""
    from packages.ai.watchdog import _is_provider_actually_available, get_watchdog

    if get_watchdog()._failure_counts.get(provider, 0) >= _FAILURE_THRESHOLD:
        return False
    # colibri is a keyless local runtime, so there is no key to look for.
    return provider == "colibri" or _is_provider_actually_available(provider)


def _candidates(active: str) -> list[str]:
    """Providers to move to, best first, that have a preset and are usable."""
    from packages.ai.brain import get_brain_preference
    from packages.ai.brain_config import PROVIDER_PRESETS, RECOMMENDED_PROVIDER_PRIORITY

    order = list(RECOMMENDED_PROVIDER_PRIORITY)
    if get_brain_preference() == "ollama":
        order = ["ollama", *(p for p in order if p != "ollama")]
    return [p for p in order if p != active and PROVIDER_PRESETS.get(p) and _usable(p)]


async def _heal_brain(summary: dict[str, Any]) -> None:
    """Replace a platform-saved Brain config whose provider cannot serve."""
    from packages.ai.brain_config import (
        PROVIDER_PRESETS, BrainConfigPatch, get_brain_config, get_brain_config_store,
    )
    from packages.ai.watchdog import BrainWatchdog, _operator_chose

    cfg = await get_brain_config()
    active = BrainWatchdog._normalize_provider(str(cfg.primary_provider))
    summary.update(brain_checked=True, active_provider=active)
    if not cfg.updated_at or _operator_chose(cfg) or _usable(active):
        return
    candidates = _candidates(active)
    if not candidates:
        summary["skipped_reason"] = "no healthy provider available"
        log.warning("self_heal: %s cannot serve and no other provider is healthy", active)
        return
    target = candidates[0]
    preset = PROVIDER_PRESETS[target]
    patch = BrainConfigPatch(
        primary_provider=target,  # type: ignore[arg-type]
        planner_model=preset.get("planner"), executor_model=preset.get("executor"),
        verifier_model=preset.get("verifier"), judge_model=preset.get("judge"),
    )
    store = await get_brain_config_store()
    # Re-checked under the store lock: an admin save may land after the read above.
    applied = await store.set_brain_config(patch, actor=_ACTOR, skip_if=_operator_chose)
    # Reads prefer Mongo, so a write that only reached the mirror will not survive.
    persisted = getattr(store, "last_mongo_persisted", True) is not False
    if applied.updated_by == _ACTOR and persisted:
        summary["failover_persisted"] = target
        log.info("self_heal: moved the Brain config from %s to %s", active, target)


def _brain_can_answer() -> bool:
    """Whether at least one provider is switched on and outside its cooldown."""
    from services.brain_failover import brain_availability_summary

    return int(brain_availability_summary().get("usable") or 0) > 0


def _ready_to_retry(task: Any, now: float) -> bool:
    """Blocked by an outage, within the retry budget, and past its cooldown."""
    from tasks.dispatcher import _AUTO_RETRY_MAX, blocked_cooldown_s
    from tasks.store import _ts_to_float

    reason = f"{task.blocked_reason or ''} {task.error_message or ''}".lower()
    if not any(word in reason for word in _OUTAGE_WORDS):
        return False
    if task.auto_retry_count >= _AUTO_RETRY_MAX:
        return False
    return now - _ts_to_float(task.updated_at or 0) >= blocked_cooldown_s(task.auto_retry_count)


async def _unblock_tasks(summary: dict[str, Any]) -> None:
    """Re-queue a few tasks that an outage blocked."""
    from tasks.models import TaskStatus
    from tasks.service import TaskWorkflowService
    from tasks.store import get_task_store

    if not _brain_can_answer():
        return
    store = get_task_store()
    workflow = TaskWorkflowService(store=store)
    now = time.time()
    blocked = await store.list_blocked(limit=_BLOCKED_SCAN_LIMIT)
    for seen in [t for t in blocked if _ready_to_retry(t, now)][:_MAX_UNBLOCK_PER_PASS]:
        # Re-read: the dispatcher or a person may have moved it since the listing.
        task = await store.get(seen.task_id)
        if task is None or task.status is not TaskStatus.BLOCKED or not _ready_to_retry(task, now):
            continue
        # reset_auto_retry=False: clearing the budget would retry forever.
        workflow.retry(task, actor="system:self_heal", reset_auto_retry=False)
        task.status = TaskStatus.TODO
        task.auto_retry_count += 1
        task.add_log(
            f"Unblocked by self-heal (auto-retry #{task.auto_retry_count})",
            event_type="self_healed", actor="system:self_heal", task_status=TaskStatus.TODO,
        )
        await store.update(task)
        summary["tasks_unblocked"] += 1


def _trace(summary: dict[str, Any]) -> None:
    log.info("self_heal: %s", summary)
    try:
        from langfuse_obs import emit_agency_observation

        emit_agency_observation(operation="self_heal", actor="system:self_heal",
                                status="ok", metadata=summary)
    except Exception:  # noqa: BLE001 - tracing must never fail a pass
        log.debug("self_heal: trace not emitted", exc_info=True)


async def self_heal_brain_and_unblock_tasks() -> dict[str, Any]:
    """Run one self-healing pass and return a summary of what it did. Never raises."""
    summary: dict[str, Any] = {
        "brain_checked": False, "failover_persisted": None,
        "tasks_unblocked": 0, "skipped_reason": None,
    }
    for name, step in (("brain check", _heal_brain), ("task unblock", _unblock_tasks)):
        try:
            await step(summary)
        except Exception:  # noqa: BLE001 - one failing step must not stop the other
            summary["skipped_reason"] = f"{name} failed"
            log.exception("self_heal: %s failed", name)
    if summary["failover_persisted"] or summary["tasks_unblocked"]:
        _trace(summary)
    return summary


async def _self_heal_tick() -> None:
    """Self-healing pass for the scheduler tick; the pass itself never raises."""
    await self_heal_brain_and_unblock_tasks()
