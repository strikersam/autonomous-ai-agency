"""The backend deploys only when someone asks for it.

History: Render auto-deployed local-llm-server on every push to master, and
this workflow once also fired the deploy hook on the same push (two builds per
merge, 2026-10-08). On 2026-11-27 auto-deploy was switched off entirely to save
the free plan's monthly quota: about 100 deploys between 2026-11-02 and
2026-11-16 (every merge, dependabot included) restarted the agency every ~3.4 h,
and Render suspended the workspace for "Monthly Quota Exceeded" on 2026-11-16.
The workflow now runs only on a manual dispatch, fires the hook and verifies.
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


def test_the_dispatch_fires_the_hook_and_verifies() -> None:
    steps = _steps()
    for name in ("Validate deploy hook secret is set", "Trigger Render deployment"):
        assert steps[name].get("if") == "github.event_name == 'workflow_dispatch'", name
    verify = steps["Verify the new build is actually live"]
    assert "if" not in verify
    assert "EXPECTED_SHA" in verify["env"]
