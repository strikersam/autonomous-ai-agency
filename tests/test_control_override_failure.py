from __future__ import annotations

import pytest


@pytest.mark.anyio
async def test_failed_override_read_preserves_previously_applied_local_only(monkeypatch):
    from packages.config import control_overrides, inference_settings

    applied = dict(control_overrides._applied)
    loaded_once = control_overrides._loaded_once
    monkeypatch.setattr(control_overrides, "_applied", {})
    monkeypatch.setattr(control_overrides, "_loaded_once", True)
    control_overrides.apply_overrides({"PROVIDER_PRIVACY_MODE": "local_only"})

    async def unavailable():
        raise RuntimeError("settings store unavailable")

    monkeypatch.setattr(control_overrides, "read_overrides", unavailable)
    await control_overrides.apply_from_db()

    assert inference_settings.privacy_mode() == "local_only"
    control_overrides._applied.clear()
    control_overrides._applied.update(applied)
    control_overrides._loaded_once = loaded_once


@pytest.mark.anyio
async def test_first_failed_override_read_fails_closed_until_store_recovers(monkeypatch):
    from packages.config import control_overrides, inference_settings

    applied = dict(control_overrides._applied)
    base_env = dict(control_overrides._BASE_ENV)
    monkeypatch.setattr(control_overrides, "_applied", {})
    monkeypatch.setattr(control_overrides, "_loaded_once", False)
    monkeypatch.setattr(control_overrides, "_BASE_ENV", {**base_env, "PROVIDER_PRIVACY_MODE": None})
    monkeypatch.delenv("PROVIDER_PRIVACY_MODE", raising=False)

    async def unavailable():
        raise RuntimeError("settings store unavailable")

    monkeypatch.setattr(control_overrides, "read_overrides", unavailable)
    await control_overrides.apply_from_db()
    assert inference_settings.privacy_mode() == "local_only"

    async def recovered():
        return {}

    monkeypatch.setattr(control_overrides, "read_overrides", recovered)
    await control_overrides.apply_from_db()
    assert inference_settings.privacy_mode() == inference_settings.DEFAULT_PRIVACY_MODE
    control_overrides._applied.clear()
    control_overrides._applied.update(applied)
