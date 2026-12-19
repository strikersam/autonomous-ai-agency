"""The backend deploys only when someone asks for it.

History: Render auto-deployed local-llm-server on every push to master, and
this workflow once also fired the deploy hook on the same push (two builds per
merge, 2026-10-08). On 2026-11-27 auto-deploy was switched off entirely to save
the free plan's monthly quota: about 100 deploys between 2026-11-02 and
2026-11-16 (every merge, dependabot included) restarted the agency every ~3.4 h,
and Render suspended the workspace for "Monthly Quota Exceeded" on 2026-11-16.
The workflow then ran only on a manual dispatch, fired the hook and verified.
Since 2026-12 the backend runs on Altare, which deploys from master itself; the
workflow is still manual only and verifies that the merged commit is serving.
"""
from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "deploy-backend.yml"


def _spec() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _triggers() -> dict:
    spec = _spec()
    return spec.get("on") or spec.get(True)  # PyYAML parses a bare `on:` as True


def _steps() -> dict[str, dict]:
    return {s["name"]: s for s in _spec()["jobs"]["deploy"]["steps"]}


def test_only_a_manual_dispatch_runs_the_deploy() -> None:
    triggers = _triggers()
    assert set(triggers) == {"workflow_dispatch"}, (
        f"deploy-backend.yml must not run on {sorted(set(triggers) - {'workflow_dispatch'})}: "
        "every automatic deploy spends the Render free quota"
    )


def test_the_dispatch_only_verifies_the_altare_build() -> None:
    """Altare deploys from master itself: the workflow fires no hook, it checks the commit."""
    steps = _steps()
    assert list(steps) == ["Verify the new build is actually live"]
    verify = steps["Verify the new build is actually live"]
    assert "if" not in verify
    assert "EXPECTED_SHA" in verify["env"]
    assert "go.altare.global/api/health" in verify["env"]["HEALTH_URL"]
    assert "onrender.com" not in WORKFLOW.read_text(encoding="utf-8")
