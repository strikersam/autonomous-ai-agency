"""The production app tells the outside watchdog what it may do (worker/watchdog.js)."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from services import memory_guard

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.asyncio
async def test_ping_carries_the_watchdog_signals(monkeypatch):
    from backend.server import ping

    monkeypatch.delenv("WATCHDOG_ENABLED", raising=False)
    monkeypatch.setattr(memory_guard, "_full_sweeps", 0)
    body = await ping()
    assert body == {"status": "ok", "pong": True, "watchdog": True, "restart_wanted": False}

    monkeypatch.setenv("WATCHDOG_ENABLED", "false")
    monkeypatch.setattr(memory_guard, "_full_sweeps", 2)
    body = await ping()
    assert body["watchdog"] is False and body["restart_wanted"] is True


def test_the_worker_deploys_with_the_watchdog():
    raw = (ROOT / "wrangler.jsonc").read_text(encoding="utf-8")
    config = json.loads(re.sub(r"^\s*//.*$", "", raw, flags=re.M))
    assert config["durable_objects"]["bindings"] == [{"name": "WATCHDOG", "class_name": "Watchdog"}]
    assert config["migrations"][0]["new_sqlite_classes"] == ["Watchdog"]
    assert config["triggers"]["crons"] == ["* * * * *"]
    worker = (ROOT / "worker" / "index.js").read_text(encoding="utf-8")
    assert 'export { Watchdog } from "./watchdog.js"' in worker
    assert f'BACKEND_ORIGIN = "{config["vars"]["BACKEND_ORIGIN"]}"' in worker
    assert "ALTARE_POWER_TOKEN" not in config["vars"], "the token is a Worker secret"
