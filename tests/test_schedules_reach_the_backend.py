"""Scheduled jobs call routes the backend serves, at the address it lives at, and report failure.

2026-12-23: four schedules still called the retired Render host from stale secrets, one called
a route never mounted and one a route never written; most reported success all the same.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
BACKEND = "https://autonomous-ai-agency.go.altare.global"
STALE = ("secrets.PRODUCTION_BASE_URL", "secrets.RENDER_BACKEND_URL", "onrender.com")


def _text(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def test_no_workflow_uses_the_retired_address() -> None:
    found = [(p.name, s) for p in WORKFLOWS.glob("*.yml") for s in STALE if s in p.read_text(encoding="utf-8")]
    assert found == []


@pytest.mark.parametrize("name", ["daily-digest.yml", "crispy-burn-in-check.yml", "keepalive.yml", "deploy-frontend.yml"])
def test_the_live_backend_is_the_default(name: str) -> None:
    assert BACKEND in _text(name)


def test_every_route_a_schedule_calls_is_mounted() -> None:
    from backend.server import app

    served = set(app.openapi()["paths"])
    called = {(p.name, route) for p in WORKFLOWS.glob("*.yml") if "schedule" in (yaml.safe_load(p.read_text(encoding="utf-8")).get(True) or {})
              for route in re.findall(r"\$\{?BASE_URL\}?(/api/[a-z0-9/_-]+)", p.read_text(encoding="utf-8"))}
    assert ("daily-digest.yml", "/api/admin/digest/send") in called
    assert {c for c in called if c[1] not in served} == set()


@pytest.mark.parametrize("name", ["daily-digest.yml", "keepalive.yml"])
def test_a_backend_that_is_down_turns_the_job_red(name: str) -> None:
    jobs = yaml.safe_load(_text(name))["jobs"]
    script = next(s["run"] for j in jobs.values() for s in j["steps"] if "BASE_URL" in (s.get("env") or {}))
    assert "exit 1" in script and "exit 0" not in script
