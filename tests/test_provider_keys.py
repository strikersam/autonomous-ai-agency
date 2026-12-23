from __future__ import annotations

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

import backend.provider_keys as pk
import services.brain_failover as bf

SPECS = [
    {"id": "nvidia", "tier": "free", "key_env": "NVIDIA_API_KEY"},
    {"id": "altare", "tier": "paid", "key_env": "AGENCY_ALTARE_API_KEY"},
    {"id": "minimax", "tier": "paid", "key_env": "MINIMAX_API_KEY"},
]


def test_report_marks_paid_key_set_but_out_of_chain():
    keyed = {"altare"}
    report = pk.build_report(SPECS, {"nvidia"}, lambda s: s["id"] in keyed, paid_allowed=False)
    by_id = {p.id: p for p in report.providers}
    assert report.paid_allowed is False
    assert by_id["altare"].key_present is True and by_id["altare"].in_chain is False
    # In the chain implies a usable key even if the lookup missed it.
    assert by_id["nvidia"].key_present is True and by_id["nvidia"].in_chain is True
    assert by_id["minimax"].key_present is False


def test_spec_key_present_reads_registry_env_var(monkeypatch):
    # Regression: minimax has no brain_config key mapping, so a set key read as absent.
    monkeypatch.setenv("MINIMAX_API_KEY", "x")
    assert pk.spec_key_present(SPECS[2]) is True
    monkeypatch.delenv("MINIMAX_API_KEY")
    assert pk.spec_key_present(SPECS[2]) is False


def test_paid_providers_allowed_env_or_db(monkeypatch):
    monkeypatch.setattr(bf, "_is_paid_allowed_db", lambda: False)
    monkeypatch.setenv("ALLOW_PAID_BRAIN", "false")
    assert bf.paid_providers_allowed() is False
    monkeypatch.setattr(bf, "_is_paid_allowed_db", lambda: True)
    assert bf.paid_providers_allowed() is True
    monkeypatch.setattr(bf, "_is_paid_allowed_db", lambda: False)
    monkeypatch.setenv("ALLOW_PAID_BRAIN", "true")
    assert bf.paid_providers_allowed() is True


async def _auth(request: Request) -> dict:
    if request.headers.get("Authorization") != "Bearer ok":
        raise HTTPException(status_code=401, detail="Not authenticated")
    return {"id": "u1"}


def _client(source) -> TestClient:
    app = FastAPI()
    app.include_router(pk.build_provider_keys_router(_auth, source))
    return TestClient(app)


def test_endpoint_requires_auth_and_returns_booleans_only():
    report = pk.build_report(SPECS, set(), lambda s: s["id"] == "altare", paid_allowed=False)
    client = _client(lambda: report)
    assert client.get("/api/brain/provider-keys").status_code == 401
    resp = client.get("/api/brain/provider-keys", headers={"Authorization": "Bearer ok"})
    assert resp.status_code == 200
    assert resp.json()["providers"][1] == {
        "id": "altare", "tier": "paid", "key_present": True, "in_chain": False,
    }
    assert "API_KEY" not in resp.text


def test_endpoint_hides_internal_errors():
    def broken():
        raise RuntimeError("internal detail")

    resp = _client(broken).get("/api/brain/provider-keys", headers={"Authorization": "Bearer ok"})
    assert resp.status_code == 500 and resp.json() == {"detail": "Provider key check failed"}


def test_server_mounts_provider_keys_behind_auth(client):
    assert client.get("/api/brain/provider-keys").status_code in (401, 403)
