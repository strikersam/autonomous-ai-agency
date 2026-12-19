from __future__ import annotations

import pytest
import os


@pytest.mark.anyio
async def test_failed_override_read_preserves_previously_applied_local_only(monkeypatch):
    from packages.config import control_overrides

    applied = dict(control_overrides._applied)
    loaded_once = control_overrides._loaded_once
    previous_mode = os.environ.get("PROVIDER_PRIVACY_MODE")
    if previous_mode is None:
        monkeypatch.delenv("PROVIDER_PRIVACY_MODE", raising=False)
    else:
        monkeypatch.setenv("PROVIDER_PRIVACY_MODE", previous_mode)
    monkeypatch.setattr(control_overrides, "_applied", {})
    monkeypatch.setattr(control_overrides, "_loaded_once", True)
    control_overrides.apply_overrides({"PROVIDER_PRIVACY_MODE": "local_only"})

    async def unavailable():
        raise RuntimeError("settings store unavailable")

    monkeypatch.setattr(control_overrides, "read_overrides", unavailable)
    await control_overrides.apply_from_db()

    assert os.environ.get("PROVIDER_PRIVACY_MODE") == "local_only"
    control_overrides._applied.clear()
    control_overrides._applied.update(applied)
    control_overrides._loaded_once = loaded_once


@pytest.mark.anyio
async def test_first_failed_override_read_fails_closed_until_store_recovers(monkeypatch):
    from packages.config import control_overrides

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
    assert os.environ.get("PROVIDER_PRIVACY_MODE") == "local_only"

    async def recovered():
        return {}

    monkeypatch.setattr(control_overrides, "read_overrides", recovered)
    await control_overrides.apply_from_db()
    assert "PROVIDER_PRIVACY_MODE" not in os.environ
    control_overrides._applied.clear()
    control_overrides._applied.update(applied)
