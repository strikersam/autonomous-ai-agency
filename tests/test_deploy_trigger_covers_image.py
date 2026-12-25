"""Regression guard: a backend deploy cannot report success without the new build.

Altare deploys every push to master and the workflow checks the newest commit, after
each ordinary push and twice a day for merges by GitHub's bot (see
``test_deploy_backend_single_trigger.py``). It has no ``paths:`` filter, so the old
guard that the filter covered everything ``Dockerfile.backend`` ships no longer
applies. What still matters is that the verification step can fail when the new
build never goes live.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "deploy-backend.yml"



def test_deploy_verification_cannot_pass_silently_on_failure() -> None:
    """The health step must be able to fail.

    It previously polled for any 200 starting 20s after triggering the deploy —
    while Render still served the *old* instance — and ran `exit 0` on timeout.
    A failed Render build therefore reported a green deploy job. The step must
    compare the live commit against the pushed SHA and exit non-zero when the
    new build never arrives.
    """
    text = WORKFLOW.read_text()
    assert "github.sha" in text, "the deploy check must know which commit it expects"
    assert re.search(r"^\s*exit 1\b", text, re.MULTILINE), (
        "the deploy verification step must be able to fail the job"
    )
    assert ".commit" in text, (
        "the deploy check must read the live build commit from /api/health, "
        "otherwise it cannot tell the new instance from the old one"
    )
