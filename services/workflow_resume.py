"""Which workflow runs an operator may resume, and why the others are refused.

Restart recovery deliberately leaves failed and finished runs alone (#2127, #2129),
so a failed run is revived only by an explicit ``resume_failed`` call. Pure: no I/O.
"""

from __future__ import annotations

from typing import Any

RESUMABLE_STATUSES = ("failed", "cancelled")


def resume_refusal(run: Any) -> str | None:
    """Why *run* cannot be resumed, or ``None`` when it can.

    A run that finished every phase and then failed verification has nothing
    left to run: resuming it would skip every phase and fail the same way.
    """
    if run.status not in RESUMABLE_STATUSES:
        return f"only a failed or cancelled run can be resumed (status: {run.status})"
    if getattr(run, "_request", None) is None:
        return "the run has no stored request to resume from"
    verification = getattr(run, "verification", None)
    if verification is not None and not getattr(verification, "passed", True):
        return "every phase finished and verification failed: nothing left to resume"
    return None
