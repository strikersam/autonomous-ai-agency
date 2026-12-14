"""GET /api/brain/failover/status names the operator's brain and whether it serves.

The Providers screen showed the operator's home PC as "Idle" while it answered
every task call, because the routing list it read never includes that PC
(2026-12-14). This field lets the screen badge the right row.
"""

from __future__ import annotations

from services import operator_brain_live as live


def test_status_carries_the_operator_brain(client, monkeypatch):
    monkeypatch.setattr(
        live, "operator_brain_status",
        lambda: {"provider_id": "ollama-local", "serving": True},
    )
    resp = client.get("/api/brain/failover/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["operator_brain"] == {"provider_id": "ollama-local", "serving": True}
    assert "providers" in body
