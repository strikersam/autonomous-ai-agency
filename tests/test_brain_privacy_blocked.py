"""Providers the privacy mode refuses are not brain capacity (incident 2026-12-19).

Production ran with ``PROVIDER_PRIVACY_MODE`` unset (``local_only``) and a home PC
reached through a tunnel: every call was refused before it was sent, yet the
availability summary counted 12 of 17 providers usable. The doctor said "healthy",
the CEO kept re-driving goals, the dispatcher kept starting tasks, and each one
failed with "all N provider(s) exhausted". These pin the summary, the doctor and the
alerts to the refused state.
"""
from __future__ import annotations

from services.brain_failover import ProviderInfo

_TUNNEL = "https://secret-home-pc.ngrok-free.dev"


def _provider(pid: str, url: str, model: str = "m") -> ProviderInfo:
    return ProviderInfo(id=pid, name=pid, tier="free", base_url=url, api_key="k",
                        default_model=model)


def _patch(monkeypatch, providers, mode):
    import services.brain_failover as bf

    monkeypatch.setenv("PROVIDER_PRIVACY_MODE", mode)
    monkeypatch.setattr(bf, "disabled_providers", lambda force=False: {})
    monkeypatch.setattr(bf, "state_is_durable", lambda: True)
    monkeypatch.setattr(
        bf, "get_failover_manager",
        lambda: type("M", (), {"get_providers": staticmethod(lambda: providers)})(),
    )


_CHAIN = [
    _provider("ollama", _TUNNEL, "qwen3:8b"),
    _provider("nvidia", "https://integrate.api.nvidia.com", "nvidia/nemotron-3-ultra-550b-a55b"),
    _provider("groq", "https://api.groq.com/openai/v1", "llama-3.3-70b-versatile"),
]


def test_local_only_with_a_tunnel_has_no_usable_provider(monkeypatch):
    from services.brain_failover import brain_availability_summary

    _patch(monkeypatch, _CHAIN, "local_only")
    s = brain_availability_summary()
    assert (s["total"], s["usable"]) == (3, 0)
    assert [b["id"] for b in s["blocked"]] == ["ollama", "nvidia", "groq"]
    assert s["privacy_mode"] == "local_only"
    # Served unauthenticated: the tunnel host must never appear.
    assert "ngrok" not in repr(s) and "secret-home-pc" not in repr(s)


def test_free_cloud_mode_makes_the_same_chain_usable(monkeypatch):
    from services.brain_failover import brain_availability_summary

    _patch(monkeypatch, _CHAIN, "local_first_free_cloud")
    s = brain_availability_summary()
    assert s["usable"] == 3 and s["blocked"] == []


def test_a_local_endpoint_stays_usable_in_local_only(monkeypatch):
    from services.brain_failover import brain_availability_summary

    _patch(monkeypatch, [_provider("ollama", "http://127.0.0.1:11434", "qwen3:8b")], "local_only")
    s = brain_availability_summary()
    assert s["usable"] == 1 and s["blocked"] == []


def test_dispatcher_holds_tasks_when_every_provider_is_refused(monkeypatch):
    from tasks.dispatcher import provider_capacity

    _patch(monkeypatch, _CHAIN, "local_only")
    assert provider_capacity(1) == 0


def test_public_doctor_fails_and_names_the_privacy_fix(client, monkeypatch):
    _patch(monkeypatch, _CHAIN, "local_only")
    r = client.get("/api/doctor/public")
    assert r.status_code == 200
    check = next(c for c in r.json()["checks"] if c["id"] == "brain_providers")
    assert check["status"] == "fail"
    assert "blocked by privacy mode local_only" in check["detail"]
    assert "Local first + free cloud" in check["explanation"]
    assert "secret-home-pc" not in r.text


def _brain_check(client) -> dict:
    r = client.get("/api/doctor/public")
    return next(c for c in r.json()["checks"] if c["id"] == "brain_providers")


def test_public_doctor_names_refused_providers_without_warning(client, monkeypatch):
    """Refused by the operator's own privacy choice is not reduced capacity (2026-12-19).

    The warning turned the Home tile to "Degraded" permanently under
    local_first_free_cloud, which refuses every paid provider by design.
    """
    chain = [_provider("ollama", "http://127.0.0.1:11434", "qwen3:8b"), *_CHAIN[1:]]
    _patch(monkeypatch, chain, "local_only")
    check = _brain_check(client)
    assert check["status"] == "pass"
    assert check["detail"].startswith("1/3 brain providers usable")
    assert "nvidia, groq" in check["detail"]


def test_free_cloud_mode_refusing_paid_providers_is_healthy(client, monkeypatch):
    chain = [*_CHAIN, _provider("anthropic", "https://api.anthropic.com", "claude"),
             _provider("aerolink", "https://api.aerolink.example", "m")]
    _patch(monkeypatch, chain, "local_first_free_cloud")
    check = _brain_check(client)
    assert check["status"] == "pass"
    assert check["detail"].startswith("3/5 brain providers usable")
    assert "blocked by privacy mode local_first_free_cloud: anthropic, aerolink" in check["detail"]


def test_a_switched_off_provider_still_warns_alongside_refused_ones(client, monkeypatch):
    import services.brain_failover as bf

    chain = [*_CHAIN, _provider("anthropic", "https://api.anthropic.com", "claude")]
    _patch(monkeypatch, chain, "local_first_free_cloud")
    monkeypatch.setattr(bf, "disabled_providers",
                        lambda force=False: {"groq": "manual: switched off"})
    check = _brain_check(client)
    assert check["status"] == "warn"
    assert "blocked by privacy mode local_first_free_cloud: anthropic" in check["detail"]
