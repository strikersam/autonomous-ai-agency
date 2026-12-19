"""The Doctor reports whether runs survive a restart (plan task B1)."""
from __future__ import annotations

from packages.runs import api as runs_api


def _check(client) -> dict:
    resp = client.get("/api/doctor")
    assert resp.status_code == 200, resp.text
    found = [c for c in resp.json()["checks"] if c["id"] == "run_durability"]
    assert len(found) == 1, "run_durability check missing from /api/doctor"
    return found[0]


def test_memory_run_storage_warns_that_runs_are_lost(client, monkeypatch):
    async def caps() -> runs_api.RunCapabilities:
        return runs_api.RunCapabilities(backend="memory", durable_lease=False, recovery="none",
                                        recovery_enabled=False, ledger_enabled=True,
                                        checkpoint_durable=False)

    monkeypatch.setattr(runs_api, "run_capabilities", caps)
    check = _check(client)
    assert check["status"] == "warn" and check["category"] == "Durable runs"
    assert "memory" in check["detail"] and "RUNS_RECOVERY_ENABLED" in check["detail"]


def test_durable_run_storage_passes(client, monkeypatch):
    async def caps() -> runs_api.RunCapabilities:
        return runs_api.RunCapabilities(backend="sqlite", durable_lease=True,
                                        recovery="same_host", recovery_enabled=True,
                                        ledger_enabled=True, checkpoint_durable=True)

    monkeypatch.setattr(runs_api, "run_capabilities", caps)
    check = _check(client)
    assert check["status"] == "pass" and "RUNS_RECOVERY_ENABLED" not in check["detail"]


def test_the_check_is_present_with_the_real_capabilities(client):
    assert _check(client)["status"] in ("pass", "warn")


def test_a_failing_capabilities_read_is_a_generic_warning(client, monkeypatch):
    async def boom() -> runs_api.RunCapabilities:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(runs_api, "run_capabilities", boom)
    check = _check(client)
    assert check["status"] == "warn" and "secret detail" not in check["detail"]
