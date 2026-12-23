"""Scheduled jobs call routes the backend serves, at the address it lives at, and report failure.

2026-12-23: four schedules still called the retired Render host from stale secrets, one called
a route never mounted and one a route never written; most reported success all the same.
"""
from __future__ import annotations

import re
import shutil
import subprocess  # nosec B404
import sys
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


def _digest_script() -> str:
    jobs = yaml.safe_load(_text("daily-digest.yml"))["jobs"]
    return next(s["run"] for j in jobs.values() for s in j["steps"] if "BASE_URL" in (s.get("env") or {}))


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("code,curl_exit,body,url,tries,ok", [
    ("200", 0, "secret plans", BACKEND, 1, True),
    ("000", 28, "", BACKEND, 1, False),  # a timeout: the message may already be out
    ("000", 7, "", BACKEND, 3, False),
    ("502", 0, "host starting", BACKEND, 3, False),
    ("502", 0, "Telegram dispatch failed", BACKEND, 1, False),
    ("401", 0, "no", BACKEND, 1, False),
    ("200", 0, "", "http://example.test", 0, False),
])
def test_the_digest_is_never_sent_twice_or_shown(tmp_path, code, curl_exit, body, url, tries, ok) -> None:
    fakes = (f"curl() {{ printf '%s' '{body}' > resp.json; printf '%s' '{code}'; return {curl_exit}; }}\n"
             "sleep() { echo slept; }\n"
             f"DIGEST_SECRET=hidden-value BASE_URL={url} DRY_RUN=false GITHUB_RUN_ID=1\n")
    script = fakes + re.sub(r"/\w+/digest_resp\.json", "resp.json", _digest_script())
    done = subprocess.run([shutil.which("bash"), "-e", "-c", script], cwd=tmp_path,  # nosec B603
                          capture_output=True, text=True, timeout=60, check=False)
    assert (done.returncode == 0) is ok, done.stdout + done.stderr
    assert done.stdout.count("attempt ") == tries and done.stdout.count("slept") == max(tries - 1, 0)
    assert "secret plans" not in done.stdout and "hidden-value" not in done.stdout


def test_the_telegram_token_stays_out_of_the_log() -> None:
    code = ("import logging; logging.basicConfig(level=logging.INFO); import telegram_service; "
            "print(logging.getLogger('httpx').isEnabledFor(logging.INFO))")
    done = subprocess.run([sys.executable, "-c", code], cwd=WORKFLOWS.parents[1],  # nosec B603
                          capture_output=True, text=True, timeout=60, check=False)
    assert done.stdout.strip() == "False", done.stderr
