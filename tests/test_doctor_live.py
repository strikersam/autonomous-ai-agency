from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

import backend.doctor_live as dl

SPECS = [
    {"id": "nvidia", "name": "NVIDIA NIM", "tier": "free", "default_model": "nv-model"},
    {"id": "groq", "name": "Groq", "tier": "free", "default_model": "groq-model"},
    {"id": "altare", "name": "Altare AI", "tier": "paid", "default_model": "qwen3.8-27b"},
    {"id": "mistral", "name": "Mistral", "tier": "free", "default_model": "m"},
]


def _info(pid: str, model: str, base_url: str = "") -> SimpleNamespace:
    return SimpleNamespace(id=pid, default_model=model, base_url=base_url)


class _Probe:
    """Fake probe: answers per provider, records the calls it got."""

    def __init__(self, outcomes: dict[str, object]):
        self.outcomes = outcomes
        self.calls: list[tuple[str, str, dict]] = []

    async def __call__(self, provider, model, **kwargs):
        self.calls.append((provider, model, kwargs))
        outcome = self.outcomes[provider]
        if isinstance(outcome, Exception):
            raise outcome
        live, status = outcome
        return SimpleNamespace(live=live, status_code=status, elapsed_ms=12)


def _run(chain, keys, probe):
    return asyncio.run(dl.build_live_report(SPECS, chain, lambda pid: pid in keys, probe))


@pytest.mark.parametrize(
    ("status", "live", "verdict"),
    [
        (200, True, "ok"),
        (429, True, "rate_limited"),
        (401, True, "key_rejected"),
        (403, True, "key_rejected"),
        (402, False, "out_of_credit"),
        (404, False, "model_missing"),
        (410, False, "model_missing"),
        (500, False, "failed"),
        (None, False, "failed"),
        (None, True, "ok"),
    ],
)
def test_verdict_mapping(status, live, verdict):
    assert dl.verdict_for(status, live) == verdict


def test_report_probes_keyed_providers_and_explains_paid_off():
    probe = _Probe({"nvidia": (True, 200), "groq": (True, 429), "altare": (True, 200)})
    chain = [_info("nvidia", "chain-model", "https://nv.example/v1"), _info("groq", "g")]
    report = _run(chain, {"nvidia", "groq", "altare"}, probe)

    by_id = {p.provider_id: p for p in report.providers}
    assert by_id["nvidia"].verdict == "ok" and by_id["nvidia"].model == "chain-model"
    assert by_id["groq"].verdict == "rate_limited"
    # Altare's key works but paid access is off, so it is not in the chain.
    assert by_id["altare"].verdict == "ok" and by_id["altare"].in_chain is False
    assert "Allow paid" in by_id["altare"].detail
    # No key and not in the chain: reported, never probed.
    assert by_id["mistral"].verdict == "not_configured"
    assert "mistral" not in {c[0] for c in probe.calls}
    # The chain's base URL (env override aware) is what gets probed.
    assert ("nvidia", "chain-model", {"base_url": "https://nv.example/v1"}) in probe.calls
    assert report.ready is True and report.ok == 2 and report.probed == 3 and report.in_chain == 2
    assert report.providers[-1].provider_id == "mistral"


def test_not_ready_when_only_out_of_chain_providers_work():
    probe = _Probe({"nvidia": (False, 401), "altare": (True, 200)})
    report = _run([_info("nvidia", "m")], {"nvidia", "altare"}, probe)
    assert report.ready is False
    assert {p.provider_id: p.verdict for p in report.providers}["nvidia"] == "key_rejected"


def test_probe_exception_is_a_failure_not_a_crash():
    probe = _Probe({"nvidia": RuntimeError("boom")})
    report = _run([_info("nvidia", "m")], {"nvidia"}, probe)
    nvidia = report.providers[0]
    assert nvidia.verdict == "failed" and "boom" not in nvidia.detail


async def _admin(request: Request) -> dict:
    token = request.headers.get("Authorization")
    if token is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if token != "Bearer admin":
        raise HTTPException(status_code=403, detail="Admin only")
    return {"id": "admin"}


def _client(sources) -> TestClient:
    app = FastAPI()
    app.include_router(dl.build_doctor_live_router(_admin, sources))
    return TestClient(app)


def _sources():
    probe = _Probe({"nvidia": (True, 200)})
    return SPECS[:1], [_info("nvidia", "m")], lambda pid: True, probe


def test_endpoint_requires_admin():
    client = _client(_sources)
    assert client.post("/api/doctor/live").status_code == 401
    assert client.post("/api/doctor/live", headers={"Authorization": "Bearer user"}).status_code == 403


def test_endpoint_returns_report_for_admin():
    resp = _client(_sources).post("/api/doctor/live", headers={"Authorization": "Bearer admin"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ready"] is True and body["providers"][0]["verdict"] == "ok"
    assert "api_key" not in resp.text


def test_endpoint_hides_internal_errors():
    def broken():
        raise RuntimeError("secret-ish internal detail")

    resp = _client(broken).post("/api/doctor/live", headers={"Authorization": "Bearer admin"})
    assert resp.status_code == 500
    assert resp.json() == {"detail": "Live check failed"}


def test_server_mounts_live_doctor_behind_auth(client):
    # Mounted on the real app: an anonymous call is refused, not 404/SPA.
    assert client.post("/api/doctor/live").status_code in (401, 403)


def test_policy_blocked_provider_is_never_probed():
    # Regression (review on #2155): a probe is a real request, so the inference
    # privacy mode (e.g. local_only) must stop it like any agency call.
    probe = _Probe({"nvidia": (True, 200), "groq": (True, 200)})
    specs = [{**SPECS[0], "policy_allowed": False}, {**SPECS[1], "policy_allowed": True}]
    report = asyncio.run(dl.build_live_report(specs, [], lambda pid: True, probe))
    by_id = {p.provider_id: p for p in report.providers}
    assert by_id["nvidia"].verdict == "policy_blocked"
    assert report.probed == 1 and [c[0] for c in probe.calls] == ["groq"]


def test_off_chain_provider_is_probed_at_its_configured_url():
    # Regression (review on #2155): an off-chain provider was probed at the probe's
    # hardcoded URL, ignoring its configured base URL.
    probe = _Probe({"altare": (True, 200)})
    spec = {**SPECS[2], "resolved_base_url": "https://custom.example/v1"}
    asyncio.run(dl.build_live_report([spec], [], lambda pid: True, probe))
    assert probe.calls == [("altare", "qwen3.8-27b", {"base_url": "https://custom.example/v1"})]


def test_resolve_spec_uses_env_url_and_policy(monkeypatch):
    from packages.ai import inference_policy

    monkeypatch.setenv("MINIMAX_BASE_URL", "https://mm.example/v1")
    seen = []
    monkeypatch.setattr(inference_policy, "permits", lambda pid, url, model: seen.append(url) or False)
    spec = {"id": "minimax", "base_url_env": "MINIMAX_BASE_URL",
            "default_base_url": "https://api.minimax.chat/v1", "default_model": "m"}
    out = dl._resolve_spec(spec, {})
    assert out["resolved_base_url"] == "https://mm.example/v1"
    assert out["policy_allowed"] is False and seen == ["https://mm.example/v1"]


def test_resolve_spec_fails_closed_when_policy_unreadable(monkeypatch):
    from packages.ai import inference_policy

    def boom(*_a):
        raise RuntimeError("policy unreadable")

    monkeypatch.setattr(inference_policy, "permits", boom)
    assert dl._resolve_spec({"id": "groq", "default_base_url": "https://g"}, {})["policy_allowed"] is False


def test_policy_tightened_while_queued_blocks_the_probe(monkeypatch):
    # Regression (review on #2155): the verdict was taken before the probe waited
    # for a slot, so switching to local_only mid-run still let queued probes send.
    from packages.ai import inference_policy

    mode = {"allowed": True}
    monkeypatch.setattr(inference_policy, "permits", lambda pid, url, model: mode["allowed"])
    spec = dl._resolve_spec({**SPECS[1], "default_base_url": "https://g"}, {})
    assert spec["policy_allowed"] is True
    mode["allowed"] = False  # operator switches to local_only while the probe is queued
    probe = _Probe({"groq": (True, 200)})
    report = asyncio.run(dl.build_live_report([spec], [], lambda pid: True, probe))
    assert report.providers[0].verdict == "policy_blocked"
    assert probe.calls == [] and report.probed == 0


# --- The provider's real reason (2026-12-23: every refusal read "Failed") ----

GOOGLE_BAD_KEY = '[{"error": {"code": 400, "message": "Please pass a valid API key", "status": "INVALID_ARGUMENT"}}]'


def test_google_answers_a_bad_key_with_400_and_it_reads_key_rejected():
    from services.provider_error import provider_message

    message = provider_message(GOOGLE_BAD_KEY)
    assert dl.verdict_for(400, False, message) == "key_rejected"
    # Any other 400 stays a plain failure.
    assert dl.verdict_for(400, False, "User location is not supported for the API use.") == "failed"


def test_detail_quotes_the_provider_and_names_the_status():
    async def probe(_pid, _model, **_kw):
        return SimpleNamespace(live=False, status_code=400, elapsed_ms=9,
                               provider_message="User location is not supported for the API use.")

    row = _run([_info("nvidia", "m")], {"nvidia"}, probe).providers[0]
    assert row.verdict == "failed"
    assert "HTTP 400" in row.detail and "User location is not supported" in row.detail


def test_slow_provider_reads_timed_out_even_when_it_trickles_bytes(monkeypatch):
    monkeypatch.setattr(dl, "_PROBE_WALL_CLOCK_SEC", 0.01)

    async def probe(_pid, _model, **_kw):
        await asyncio.sleep(5)

    row = _run([_info("nvidia", "m")], {"nvidia"}, probe).providers[0]
    assert row.verdict == "timed_out" and "No answer in time" in row.detail


def test_default_probe_gives_slow_models_more_than_ten_seconds():
    assert dl._default_sources()[3].keywords["timeout"] == dl._PROBE_TIMEOUT_SEC > 10
