"""An auto-disabled provider is re-probed after a window, not lost for good.

Production 2026-12-05: mistral, siliconflow, cerebras and openrouter had been
auto-disabled with no expiry, so the brain chain held only groq, google and
nvidia. Once those three hit their free quotas, every Hermes task failed
planning with "All brain providers exhausted" while four configured providers
sat unused.
"""
from __future__ import annotations

import time

import pytest

import services.brain_failover as bf
from packages.config import control_overrides


@pytest.fixture(autouse=True)
def isolated_kv(tmp_path, monkeypatch):
    from packages.config import settings

    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "kv.db"))
    monkeypatch.setattr(bf, "_DISABLED_CACHE", ({}, 0.0))
    # Effective value 6 h, and override bookkeeping restored afterwards.
    monkeypatch.setitem(control_overrides._BASE_ENV, "PROVIDER_AUTO_DISABLE_REPROBE_HOURS", "6")
    monkeypatch.setattr(control_overrides, "_applied", {})
    monkeypatch.setenv("PROVIDER_AUTO_DISABLE_REPROBE_HOURS", "6")
    monkeypatch.setattr(settings, "provider_auto_disable_reprobe_hours_raw", "6")
    yield
    control_overrides._applied.clear()
    monkeypatch.setattr(bf, "_DISABLED_CACHE", ({}, 0.0))


def test_auto_disable_is_timed_and_expires() -> None:
    bf.auto_disable_provider("mistral", "401 invalid or expired API key")
    reason = bf.disabled_providers(force=True)["mistral"]
    until = bf.quarantine_until(reason)
    assert until is not None and 5.9 * 3600 < until - time.time() <= 6 * 3600

    expired = reason.replace(f"={int(until)}]", f"={int(time.time()) - 1}]")
    bf.set_provider_enabled("mistral", False, expired)
    assert "mistral" not in bf.disabled_providers(force=True)


def test_a_legacy_untimed_auto_disable_is_reprobed() -> None:
    bf.set_provider_enabled("siliconflow", False, "auto: 403 invalid or expired API key")
    assert "siliconflow" not in bf.disabled_providers(force=True)
    # Re-probing failed again: it is switched off once more, this time timed.
    bf.auto_disable_provider("siliconflow", "403 invalid or expired API key")
    assert bf.quarantine_until(bf.disabled_providers(force=True)["siliconflow"]) is not None


def test_operator_and_permanent_switch_offs_are_never_reprobed() -> None:
    bf.set_provider_enabled("groq", False)
    bf.auto_disable_provider("cerebras", "401 invalid or expired API key", reprobe_sec=0)
    off = bf.disabled_providers(force=True)
    assert off["groq"] == "disabled by operator"
    assert off["cerebras"] == "auto: 401 invalid or expired API key [permanent]"
    assert bf.describe_disabled_reason(off["cerebras"])["summary"] == "Invalid or expired API key"


def test_reprobe_override_takes_effect_live() -> None:
    control_overrides.apply_overrides({"PROVIDER_AUTO_DISABLE_REPROBE_HOURS": "0"})
    bf.set_provider_enabled("openrouter", False, "auto: 401 invalid key")
    assert "openrouter" in bf.disabled_providers(force=True), "0 keeps legacy entries off"
    bf.auto_disable_provider("mistral", "401 invalid key")
    assert bf.disabled_providers(force=True)["mistral"].endswith("[permanent]")

    control_overrides.apply_overrides({"PROVIDER_AUTO_DISABLE_REPROBE_HOURS": "2"})
    bf.set_provider_enabled("mistral", True)
    bf.auto_disable_provider("mistral", "401 invalid key")
    until = bf.quarantine_until(bf.disabled_providers(force=True)["mistral"])
    assert until is not None and until - time.time() <= 2 * 3600
    assert "openrouter" not in bf.disabled_providers(force=True), "legacy entry re-probed"


def test_nan_window_falls_back_to_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from packages.config import settings

    monkeypatch.setattr(settings, "provider_auto_disable_reprobe_hours_raw", "nan")
    assert settings.provider_auto_disable_reprobe_sec == 6 * 3600.0


def test_a_timed_model_access_disable_keeps_its_remedy() -> None:
    bf.auto_disable_provider("google", "no accessible model (404 model_not_found)")
    out = bf.describe_disabled_reason(bf.disabled_providers(force=True)["google"])
    assert out["code"] == "404"
    assert "Top up" not in out["action"] and "re-probed automatically" in out["action"]
