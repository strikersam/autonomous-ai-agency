"""tests/test_brain_watchdog.py — Brain watchdog failover tests."""
from __future__ import annotations

import importlib
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

# V2.0 Modernization: brain_watchdog moved to packages/ai/watchdog.py and
# brain_config_store moved to packages/ai/brain_config.py. Import directly
# from packages/ to avoid the heavy services/__init__.py cascade.
from packages.ai.watchdog import BrainWatchdog, reset_watchdog
from packages.ai import watchdog as _bw
from packages.ai import brain_config as _bcs


@pytest.fixture(autouse=True)
def _reset():
    reset_watchdog()
    yield
    reset_watchdog()


class TestBrainWatchdog:
    def test_success_resets_counter(self):
        wd = BrainWatchdog(max_failures=3)
        wd.record_failure("cerebras")
        wd.record_failure("cerebras")
        assert wd._failure_counts["cerebras"] == 2
        wd.record_success("cerebras")
        assert wd._failure_counts["cerebras"] == 0

    def test_no_failover_below_threshold(self):
        wd = BrainWatchdog(max_failures=3)
        assert wd.record_failure("cerebras") is None
        assert wd.record_failure("cerebras") is None

    def test_record_failure_logs_auth_cause(self, caplog):
        # A 401 must be logged as a key problem so "which provider keys work?"
        # is answerable from the failure log itself.
        wd = BrainWatchdog(max_failures=3)
        with caplog.at_level("WARNING"):
            wd.record_failure("anthropic-claude", status_code=401)
        assert any("check/rotate the API key" in r.message for r in caplog.records)

    def test_record_failure_logs_rate_limit_cause(self, caplog):
        wd = BrainWatchdog(max_failures=3)
        with caplog.at_level("WARNING"):
            wd.record_failure("nvidia", status_code=429)
        assert any("rate limited" in r.message for r in caplog.records)

    def test_record_failure_backward_compatible_without_status(self, caplog):
        # The status is optional: the historical single-arg call must still work
        # and must not append a cause clause when no status is known.
        wd = BrainWatchdog(max_failures=3)
        with caplog.at_level("WARNING"):
            assert wd.record_failure("cerebras") is None
        record = next(r for r in caplog.records if "cerebras failure #1" in r.message)
        assert " — " not in record.message   # no cause suffix without a status
        assert wd._failure_counts["cerebras"] == 1

    @patch.object(BrainWatchdog, "_persist_failover")
    @patch.object(BrainWatchdog, "_notify_failover")
    def test_failover_triggers_at_threshold(self, mock_notify, mock_persist):
        wd = BrainWatchdog(max_failures=3)
        # PR #1046: priority is now nvidia-first (nvidia, cerebras, groq, ollama).
        # When cerebras fails, nvidia is the first available candidate.
        with patch.object(_bw, "_is_provider_actually_available",
                          side_effect=lambda p: p in ("nvidia", "groq")):
            wd.record_failure("cerebras")
            wd.record_failure("cerebras")
            result = wd.record_failure("cerebras")

        assert result == "nvidia"
        mock_persist.assert_called_once_with("cerebras", "nvidia")
        # Announced from the persist task once the write lands (tested below).
        mock_notify.assert_not_called()
        assert wd._failure_counts["cerebras"] == 0

    @patch.object(BrainWatchdog, "_persist_failover")
    @patch.object(BrainWatchdog, "_notify_failover")
    def test_failover_skips_provider_without_key(self, mock_notify, mock_persist):
        wd = BrainWatchdog(max_failures=2)
        with patch.object(_bw, "_is_provider_actually_available",
                          side_effect=lambda p: p == "nvidia"):
            wd.record_failure("cerebras")
            result = wd.record_failure("cerebras")

        assert result == "nvidia"

    @patch.object(BrainWatchdog, "_persist_failover")
    @patch.object(BrainWatchdog, "_notify_failover")
    def test_no_failover_candidates(self, mock_notify, mock_persist):
        wd = BrainWatchdog(max_failures=1)
        with patch.object(_bw, "_is_provider_actually_available",
                          return_value=False):
            result = wd.record_failure("cerebras")

        assert result is None
        mock_persist.assert_not_called()

    @patch.object(BrainWatchdog, "_persist_failover")
    @patch.object(BrainWatchdog, "_notify_failover")
    def test_failover_log_recorded(self, mock_notify, mock_persist):
        wd = BrainWatchdog(max_failures=1)
        with patch.object(_bw, "_is_provider_actually_available",
                          side_effect=lambda p: p == "groq"):
            wd.record_failure("cerebras")

        assert len(wd.failover_log) == 1
        entry = wd.failover_log[0]
        assert entry["from_provider"] == "cerebras"
        assert entry["to_provider"] == "groq"

    def test_status_returns_current_state(self):
        wd = BrainWatchdog(max_failures=5)
        wd.record_failure("nvidia")
        wd.record_failure("nvidia")
        s = wd.status()
        assert s["failure_counts"]["nvidia"] == 2
        assert s["max_failures"] == 5
        assert s["failover_count"] == 0


# ── An operator's saved Brain config survives a failover (2026-12-20) ───────

class _Store:
    """In-memory stand-in for BrainConfigStore."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.saved = []

    async def get_brain_config(self):
        return self.cfg

    async def set_brain_config(self, patch, actor, skip_if=None):
        if skip_if is not None and skip_if(self.cfg):
            return self.cfg
        self.saved.append((patch, actor))
        return self.cfg.model_copy(update={"updated_by": actor})


def _cfg(updated_by: str, updated_at: str = "2026-12-20T13:40:00Z"):
    return _bcs.BrainConfig(
        primary_provider="nvidia",
        planner_model="qwen/qwen4-35b-a3b",
        executor_model="qwen/qwen4-35b-a3b",
        verifier_model="qwen/qwen4-35b-a3b",
        judge_model="qwen/qwen4-35b-a3b",
        updated_at=updated_at,
        updated_by=updated_by,
    )


async def _persist(monkeypatch, cfg, provider="nvidia"):
    store = _Store(cfg)

    async def _get_store():
        return store

    monkeypatch.setattr(_bcs, "get_brain_config_store", _get_store)
    wrote = await _bw._persist_preset(provider)
    return wrote, store


async def test_failover_keeps_a_config_the_operator_saved(monkeypatch):
    """An admin's pick must not be replaced by a preset whose model may be down."""
    wrote, store = await _persist(monkeypatch, _cfg("admin@llmrelay.local"))
    assert wrote is False
    assert store.saved == []


@pytest.mark.parametrize("actor", [
    "brain_watchdog", "cold_start:brain_preference", "startup_migration_safe_default",
    "self_heal", "auto_model_retirement",
])
async def test_failover_still_replaces_a_config_the_platform_saved(monkeypatch, actor):
    wrote, store = await _persist(monkeypatch, _cfg(actor))
    assert wrote is True
    patch_, by = store.saved[0]
    assert by == "brain_watchdog"
    assert patch_.primary_provider == "nvidia"
    assert patch_.planner_model == _bcs.PROVIDER_PRESETS["nvidia"]["planner"]


@pytest.mark.parametrize("actor", ["systems-team@corp.com", "self_healer@corp.com", "service:telegram"])
async def test_a_person_whose_name_starts_like_an_automatic_actor_is_still_a_person(monkeypatch, actor):
    wrote, store = await _persist(monkeypatch, _cfg(actor))
    assert wrote is False
    assert store.saved == []


async def test_failover_writes_when_nothing_was_ever_saved(monkeypatch):
    wrote, store = await _persist(monkeypatch, _cfg("", updated_at=""))
    assert wrote is True
    assert len(store.saved) == 1


@pytest.mark.parametrize("actor", ["system_admin@corp.com", "self_heal_ops@corp.com", "cold_start:x@corp.com"])
async def test_an_email_is_a_person_even_with_an_automatic_actor_prefix(monkeypatch, actor):
    """An admin email is saved as updated_by, so any address is the operator's pick."""
    wrote, store = await _persist(monkeypatch, _cfg(actor))
    assert wrote is False
    assert store.saved == []


@pytest.mark.parametrize("written, notified", [(True, True), (False, False)])
async def test_failover_is_announced_only_when_the_config_was_written(monkeypatch, written, notified):
    """A kept operator config means the agency did not switch, so saying it did is false."""
    import asyncio

    async def _fake_persist(provider):
        assert provider == "nvidia"
        return written

    monkeypatch.setattr(_bw, "_persist_preset", _fake_persist)
    wd = BrainWatchdog(max_failures=1)
    with patch.object(BrainWatchdog, "_notify_failover") as mock_notify, \
            patch.object(_bw, "_is_provider_actually_available", side_effect=lambda p: p == "nvidia"):
        assert wd.record_failure("cerebras") == "nvidia"
        for _ in range(3):
            await asyncio.sleep(0)
    assert mock_notify.called is notified
    if notified:
        mock_notify.assert_called_once_with("cerebras", "nvidia")


async def test_a_mirror_only_write_is_not_announced(monkeypatch):
    """Reads prefer the Mongo document, so a sqlite-only write is reverted.

    ``set_brain_config`` returns the merged config even when the Mongo write
    failed; announcing that as a switch reported a failover the next read undid.
    """
    class _MirrorOnlyStore(_Store):
        last_mongo_persisted = False

    store = _MirrorOnlyStore(_cfg("cold_start:brain_preference"))

    async def _get_store():
        return store

    monkeypatch.setattr(_bcs, "get_brain_config_store", _get_store)
    assert await _bw._persist_preset("nvidia") is False
    assert len(store.saved) == 1  # the attempt is recorded, the notice is not sent


async def test_a_save_that_lands_while_failing_over_is_kept(monkeypatch):
    """The guard is re-checked on the config loaded under the store lock.

    The fast check reads the cache, which can still hold a platform-saved config
    while an admin save is persisting; the write must not then replace that save.
    """
    store = _bcs.BrainConfigStore()
    platform = _cfg("cold_start:brain_preference")
    operator = _cfg("admin@llmrelay.local")
    persisted = []

    async def _load():
        return operator  # what the admin's save left on disk

    async def _persist_doc(cfg):
        persisted.append(cfg)

    import time as _t
    store._cache, store._cache_at = platform, _t.monotonic()  # stale view
    monkeypatch.setattr(store, "_load_unlocked", _load)
    monkeypatch.setattr(store, "_persist_unlocked", _persist_doc)

    async def _get_store():
        return store

    monkeypatch.setattr(_bcs, "get_brain_config_store", _get_store)
    assert await _bw._persist_preset("nvidia") is False
    assert persisted == []
    assert (await store.get_brain_config()).updated_by == "admin@llmrelay.local"


async def test_store_write_without_a_guard_is_unchanged(monkeypatch):
    store = _bcs.BrainConfigStore()
    persisted = []

    async def _load():
        return _cfg("admin@llmrelay.local")

    async def _persist_doc(cfg):
        persisted.append(cfg)

    monkeypatch.setattr(store, "_load_unlocked", _load)
    monkeypatch.setattr(store, "_persist_unlocked", _persist_doc)
    applied = await store.set_brain_config(_bcs.BrainConfigPatch(primary_provider="groq"), actor="self_heal")
    assert applied.primary_provider == "groq" and applied.updated_by == "self_heal"
    assert len(persisted) == 1


def test_the_failover_notice_really_goes_out(monkeypatch):
    """It called a method NotificationDispatcher does not have, so Telegram never heard of a switch."""
    import telegram_service

    sent: list[str] = []
    monkeypatch.setattr(telegram_service.NotificationDispatcher, "_notify_telegram", lambda self, m: sent.append(m))
    BrainWatchdog(max_failures=3)._notify_failover("ollama", "nvidia")
    assert len(sent) == 1 and "ollama -> nvidia" in sent[0]


async def test_the_notice_does_not_depend_on_the_run_that_triggered_it(monkeypatch):
    import asyncio
    import contextvars

    run = contextvars.ContextVar("run", default="none")
    seen: list[str] = []

    async def written(_provider):
        return True

    monkeypatch.setattr(_bw, "_persist_preset", written)
    monkeypatch.setattr(BrainWatchdog, "_notify_failover", lambda self, old, new: seen.append(f"{old}>{new} {run.get()}"))
    run.set("a finished run")
    BrainWatchdog(max_failures=3)._persist_failover("ollama", "nvidia")
    await asyncio.sleep(0.05)
    assert seen == ["ollama>nvidia none"]


def test_a_notice_telegram_refuses_is_logged_without_the_token(monkeypatch, caplog):
    import httpx
    import telegram_service

    class Now:
        def __init__(self, target, daemon):
            self.start = target

    monkeypatch.setenv("ALLOW_TEST_TELEGRAM", "1")
    monkeypatch.setattr(telegram_service.threading, "Thread", Now)
    monkeypatch.setattr(httpx.Client, "post", lambda self, url, json: httpx.Response(401, request=httpx.Request("POST", url)))
    sender = telegram_service.NotificationDispatcher()
    sender.telegram_token, sender.telegram_chat_ids = "not-a-real-token", [7]
    sender._notify_telegram("hello")
    assert "HTTP 401" in caplog.text and "not-a-real-token" not in caplog.text
