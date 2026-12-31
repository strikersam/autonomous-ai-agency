"""tasks/verification.py — rule 49: no task is done without an independent verdict.

A task reaches DONE only when a verifier that did not do the work has returned
PASS or PASS+NOTES. The verdict travels with the task as a report: what was
checked, what was found broken, what got fixed, and the evidence behind it, so
an operator can see the proof instead of trusting a "done".

Two verifiers exist today:

* the agent loop's **judge**, a separate role and model that reviews the whole
  run after the executor and per-step verifier finish (``agent/loop.py``);
* a **person** who reviews the result and accepts it.

The judge's approval counts only with proof behind it: the step's tests ran
and passed (``executed_checks``) and, for a UI change, every changed page was
screenshotted in a real browser (``ui_evidence``, agent/ui_evidence.py).

Two rules on top (operator, 2026-12-25): an approved report from a scheduled scan that changed no
file needs no test, and changed files count only once they are in a pull request (``task_verdict``).
And one from 2026-12-26: a result made of words (a report, or documents) with claims the reviewer found
unproven is sent back instead of passing with notes (``unproven_claims``).

The gate lives in ``TaskWorkflowService.transition`` and ``create_task`` (both
see the actor). Code that assigns ``task.status`` directly must call
``settle_success`` instead; the two CEO-dispatch paths in ``backend/server.py``
do. Re-opening a task retires its verdict, so a new run needs a new one. The
gate is the ``TASK_VERIFICATION_REQUIRED`` platform control, on by default.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Literal, Union

from pydantic import BaseModel, Field, field_validator

log = logging.getLogger("qwen-proxy")

Verdict = Literal["PASS", "PASS+NOTES", "FAIL"]
PASSING: frozenset[str] = frozenset({"PASS", "PASS+NOTES"})
_MAX_ITEMS = 40
_MAX_ITEM_CHARS = 600

# Actors that are software, not a person. Anything else is a human user id or
# email. "telegram_bot" is deliberately absent: it relays a person's tap on
# Approve in Telegram (telegram_bot.py), so that decision is a human one.
_MACHINE_PREFIXES = (
    "agent:", "agent-", "runtime:", "system:", "scheduler:", "ceo:", "workflow:",
    "service:", "api_key:", "judge:", "verifier:",
)
_MACHINE_NAMES = frozenset({
    "agent", "ceo", "system", "runtime", "scheduler", "internal_agent", "workflow", "judge", "verifier",
})

WAITING_REASON = "Waiting for an independent verifier (rule 49)"
# On a scheduled job whose whole result is its report: it looks, and changes nothing.
REPORT_ONLY_TAG = "report-only"


def _clip(items: list[str]) -> list[str]:
    out = [str(i).strip()[:_MAX_ITEM_CHARS] for i in items if str(i).strip()]
    return out[:_MAX_ITEMS]


class TaskVerification(BaseModel):
    """An independent verifier's report on a task's result."""

    verdict: Verdict
    verifier: str = Field(..., min_length=1, max_length=200)
    checked: list[str] = Field(default_factory=list)
    defects_found: list[str] = Field(default_factory=list)
    fixed: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    notes: str = Field(default="", max_length=4000)
    verified_at: Union[float, str] = Field(default_factory=time.time)

    @field_validator("checked", "defects_found", "fixed", "evidence", mode="before")
    @classmethod
    def _bounded(cls, v: Any) -> list[str]:
        return _clip(list(v or []))

    @property
    def passed(self) -> bool:
        """True for PASS and PASS+NOTES."""
        return self.verdict in PASSING


def is_human_actor(actor: str | None) -> bool:
    """A person (user id or email), as opposed to an agent, runtime or system."""
    a = (actor or "").strip().lower()
    return bool(a) and a not in _MACHINE_NAMES and not a.startswith(_MACHINE_PREFIXES)


def human_acceptance(actor: str) -> TaskVerification:
    """A person accepting the result is the independent verifier."""
    return TaskVerification(
        verdict="PASS",
        verifier=actor,
        checked=[f"Result reviewed and accepted by {actor}"],
    )


def _judge_verdict(judge: dict[str, Any]) -> Verdict | None:
    raw = str(judge.get("verdict") or "").strip().upper()
    if raw == "APPROVED":
        notes_flag = any(str(judge.get(k, "")).upper() == "WARN" for k in ("security", "correctness"))
        return "PASS+NOTES" if notes_flag else "PASS"
    if raw == "APPROVED_WITH_CONDITIONS":
        return "PASS+NOTES"
    if raw in {"REJECTED", "BLOCKED"}:
        return "FAIL"
    return None


_NO_CLAIM = re.compile(
    r"\W*(?:(?:there (?:are|is) )?(?:none|n/?a|nil|null|nothing|no|false|empty)?(?: (?:were|found|identified|unproven|unsupported|claims?))*"
    r"|all (?:the )?claims (?:are|were) (?:supported|proven|verified|backed))\W*", re.IGNORECASE)


_REMARKS = frozenset({"reason", "reasoning", "why", "explanation", "note", "notes", "evidence", "severity", "comment"})


def _claims(value: Any) -> list[str]:
    """The reviewer's claims as text, however the model shaped them; "none" is no claim."""
    if isinstance(value, dict):
        claim = _claims(value.get("claim"))
        if claim:
            return claim
        rest = {k: v for k, v in value.items() if k != "claim"}
        # Why there is no claim is not one; an object with nothing but such remarks still counts.
        said = [v for k, v in rest.items() if str(k).lower() not in _REMARKS]
        value = said if said or "claim" in value else list(rest.values())
    if isinstance(value, (list, tuple)):
        return [claim for item in value for claim in _claims(item)]
    return [value] if isinstance(value, str) and value.strip() and not _NO_CLAIM.fullmatch(value) else []


def unproven_claims(raw: dict[str, Any] | None) -> list[str]:
    """What the reviewer found unproven in a result that is only words: a report or documents.

    Code is proven by its checks, so for a code change such remarks do not count.
    """
    judge = (raw or {}).get("judge")
    claims = _claims(judge.get("unproven")) if isinstance(judge, dict) else []
    steps = (raw or {}).get("steps") or []
    if any(not _docs_only(s) or not _docs_only(
            {"changed_files": [*(s.get("moved_files") or []), *(s.get("deleted_files") or [])]}) for s in steps):
        return []
    return _clip(claims)[:10]


def _step_lines(steps: list[dict[str, Any]]) -> tuple[list[str], list[str], list[str]]:
    checked: list[str] = []
    defects: list[str] = []
    fixed: list[str] = []
    for i, step in enumerate(steps, 1):
        desc = str(step.get("description") or f"step {i}")[:200]
        status = step.get("status")
        files = step.get("changed_files") or []
        if status == "applied":
            what = f"{len(files)} file(s)" if files else "no file changes"
            checked.append(f"Step {i} '{desc}': passed the step verifier ({what})")
        elif status == "failed":
            phase = step.get("failure_phase") or "execution"
            issues = "; ".join(str(x) for x in (step.get("issues") or [])[:3]) or "no detail"
            defects.append(f"Step {i} '{desc}' failed {phase}: {issues}")
        for check in step.get("executed_checks") or []:
            checked.append(f"Step {i} '{desc}': ran {check}")
        for issue in step.get("resolved_issues") or []:
            defects.append(f"Step {i} '{desc}': {issue}")
            fixed.append(f"Step {i} '{desc}': fixed on retry, then passed: {issue}")
    return checked, defects, fixed


# Prose only. Not .txt: requirements.txt, constraints.txt and CMakeLists.txt
# change what runs, so they stay subject to checks.
_DOC_SUFFIXES = (".md", ".rst")


def _docs_only(step: dict[str, Any]) -> bool:
    """A step that changed only documentation, which no check can run on."""
    return all(str(f).lower().endswith(_DOC_SUFFIXES) for f in step.get("changed_files") or [])


def _norm_path(path: Any) -> str:
    return str(path or "").replace("\\", "/").lstrip("./").casefold()


def _uncovered_python_files(step: dict[str, Any]) -> list[str]:
    changed = [str(f) for f in step.get("changed_files") or [] if str(f).lower().endswith(".py")]
    covered: set[str] = set()
    for result in step.get("check_results") or []:
        if not isinstance(result, dict):
            continue
        if result.get("check_id") != "unit:pytest" or result.get("status") != "passed":
            continue
        covered.update(_norm_path(f) for f in result.get("files") or [])
    return [f for f in changed if _norm_path(f) not in covered]


def _unchecked(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Applied steps that changed something checkable without a covering pass.

    Documentation steps are exempt: every code task must also edit both
    changelogs (rule 34), checks only run on code, and the judge reviews the
    docs in the diff. Requiring a check of them kept every agent task out of DONE.
    Each changed Python module also needs coverage in a passing targeted pytest
    result; another module's test cannot stand in for it.
    """
    changed = [s for s in steps if s.get("status") == "applied" and s.get("changed_files")]
    return [
        s for s in changed
        if not _docs_only(s)
        and (not s.get("executed_checks") or _uncovered_python_files(s))
    ]


def _executed(steps: list[dict[str, Any]]) -> bool:
    """Every step that changed checkable files ran tests that passed (and there was one)."""
    changed = [s for s in steps if s.get("status") == "applied" and s.get("changed_files")]
    return any(not _docs_only(s) for s in changed) and not _unchecked(steps)


def _documents_checked(raw: dict[str, Any]) -> bool:
    """A documents-only change the independent verifier read whole and checked in its sandbox.

    Only that second reviewer's run counts (``independent``): the judge of the run that wrote
    the documents approving them is not enough, and nor is an approval without the checks.
    """
    changed = [s for s in raw.get("steps") or [] if s.get("status") == "applied" and s.get("changed_files")]
    return raw.get("independent") is True and bool(changed) and all(
        _docs_only(s) and any(isinstance(r, dict) and r.get("check_id") == "docs:content" and r.get("status") == "passed"
                              for r in s.get("check_results") or [])
        for s in changed)


def _why_unchecked(steps: list[dict[str, Any]]) -> str:
    """What the checks of the untested steps reported, for the waiting note."""
    parts: list[str] = []
    for step in _unchecked(steps)[:3]:
        files = ", ".join(str(f) for f in (step.get("changed_files") or [])[:3])
        results = [r for r in step.get("check_results") or [] if isinstance(r, dict)]
        said = "; ".join(f"{r.get('status')}: {r.get('reason') or r.get('check_id')}" for r in results[:2])
        uncovered = _uncovered_python_files(step)
        if uncovered:
            said = "; ".join(filter(None, [said, f"no passing targeted pytest covers: {', '.join(uncovered[:3])}"]))
        parts.append(f"{files} ({said or 'no check ran'})")
    return "; ".join(parts)


def _ui_proof_gap(raw: dict[str, Any]) -> str | None:
    """Why a run's UI change lacks screenshot proof, or None when it has it."""
    from agent.ui_evidence import ui_files

    if not ui_files(list(raw.get("steps") or [])):
        return None
    shots = [e for e in raw.get("ui_evidence") or [] if isinstance(e, dict)]
    missing = [e for e in shots if not e.get("shot_id")]
    if not shots:
        from agent.ui_evidence import enabled

        why = "" if enabled() else " because AGENT_UI_EVIDENCE is off"
        return f"it changed the UI, but no screenshot of the result was taken{why}"
    if missing:
        gaps = "; ".join(f"{e.get('page')}: {e.get('error')}" for e in missing[:3])
        return f"it changed the UI, but not every changed page could be screenshotted ({gaps})"
    return None


def is_report_task(task: Any) -> bool:
    """A task the scheduler created from a job marked as report-only."""
    return getattr(task, "source", None) == "scheduler" and REPORT_ONLY_TAG in (getattr(task, "tags", None) or [])


def _touched(steps: list[dict[str, Any]]) -> bool:
    return any(s.get(key) for s in steps for key in ("changed_files", "moved_files", "deleted_files"))


def _only_reported(raw: dict[str, Any]) -> bool:
    """Every step worked, none changed a file or was planned to, and the run says what it found."""
    from agent.judge_brief import conclusions

    steps = list(raw.get("steps") or [])
    planned = (raw.get("plan") or {}).get("steps") or []
    return (
        bool(steps) and all(s.get("status") == "applied" for s in steps) and not _touched(steps)
        and not any(s.get("type") in ("edit", "create") for s in planned)
        and not raw.get("commits") and not raw.get("pr_url")
        and bool(conclusions(steps).strip())
    )


def _undelivered(raw: dict[str, Any]) -> bool:
    """The run changed files, and they are in no pull request."""
    from tasks.independent_verifier import PR_RE

    return _touched(list(raw.get("steps") or [])) and not PR_RE.fullmatch(str(raw.get("pr_url") or "").strip())


def _unbacked_reason(raw: dict[str, Any], report_only: bool = False) -> str | None:
    if report_only and _only_reported(raw):
        return None
    steps = list(raw.get("steps") or [])
    if not _executed(steps) and not _documents_checked(raw):
        from agent import empirical_verify

        if not empirical_verify.enabled():
            return (
                "no tests or checks were run against it because AGENT_EMPIRICAL_VERIFY is off, "
                "so it is not verified yet (rule 49). Turn it on, or check the result yourself."
            )
        detail = _why_unchecked(steps)
        if detail:
            return (
                f"no tests or checks were run against it — {detail}, so it is not verified yet "
                "(rule 49). Add a test that covers the change, or check the result yourself."
            )
        changed = [s for s in steps if s.get("status") == "applied" and s.get("changed_files")]
        if changed and all(_docs_only(s) for s in changed):
            why = next((r.get("reason") for s in changed for r in s.get("check_results") or []
                        if isinstance(r, dict) and r.get("check_id") == "docs:content" and r.get("reason")), None)
            if why:
                return f"its documents are {why}, so it is not verified yet (rule 49)."
            return ("it changed only documentation, which no test can check, so it is not "
                    "verified yet (rule 49). Check the result yourself.")
        return ("no tests or checks were run against it, so it is not verified yet (rule 49). "
                "Check the result yourself.")
    gap = _ui_proof_gap(raw)
    if gap:
        return f"{gap}, so it is not verified yet (rule 49). Check the page yourself."
    return None


def unbacked_note(raw: dict[str, Any] | None, *, report_only: bool = False) -> str | None:
    """Why an approving judge did not count as a pass, or None."""
    if not isinstance(raw, dict) or not isinstance(raw.get("judge"), dict):
        return None
    if _judge_verdict(raw["judge"]) in PASSING and not unproven_claims(raw):
        reason = _unbacked_reason(raw, report_only)
        if reason:
            return f"The reviewing agent approved the change, but {reason}"
        return _evidence_note(raw)
    return None


def _ui_lines(raw: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(checked lines, evidence lines) for the run's screenshots."""
    from tasks.screenshots import evidence_line

    checked: list[str] = []
    evidence: list[str] = []
    for e in raw.get("ui_evidence") or []:
        if isinstance(e, dict) and e.get("shot_id"):
            checked.append(f"Opened {e.get('page')} in a real browser and captured a screenshot")
            evidence.append(evidence_line(str(e["shot_id"]), str(e.get("url") or e.get("page"))))
    return checked, evidence


def verification_from_run(raw: dict[str, Any] | None, *, report_only: bool = False) -> TaskVerification | None:
    """Build the report from an agent-loop result; None if no judge ran.

    The judge is a separate role that reviews the finished run, so its verdict
    is the independent one. The per-step lines and screenshots are the
    evidence behind it. When the run carries an evidence report
    (agent/verification_evidence.py), its deterministic decision can only make
    the verdict stricter: see ``apply_evidence``. *report_only*: see ``task_verdict``.
    """
    return apply_evidence(_judge_report(raw, report_only), raw)


def task_verdict(task: Any, raw: dict[str, Any] | None) -> tuple[TaskVerification | None, str | None]:
    """(verdict, why an approval does not count) for *task*'s finished run.

    The work of a report task is its report, so an approval of it needs no test. An approval of
    changed files is withheld until they are in a pull request: the workspace is discarded, so
    otherwise the task would be done and the work gone. A high-risk change keeps its verdict: it
    is held for a person in any case (``approval_reason``).
    """
    report_only = is_report_task(task)
    verdict = verification_from_run(raw, report_only=report_only)
    if verdict is not None and verdict.passed and _undelivered(raw or {}):
        note = ("The change was approved, but it is in no pull request, so it is not delivered "
                "and the task is not done (rule 49).")
        return (verdict if approval_reason(raw) else None), note
    return verdict, unbacked_note(raw, report_only=report_only)


def _judge_report(raw: dict[str, Any] | None, report_only: bool = False) -> TaskVerification | None:
    if not isinstance(raw, dict):
        return None
    judge = raw.get("judge") or {}
    verdict = _judge_verdict(judge) if isinstance(judge, dict) else None
    if verdict is None:
        return None
    steps = list(raw.get("steps") or [])
    unproven = unproven_claims(raw) if verdict in PASSING else []
    if unproven:
        verdict = "FAIL"
    if verdict in PASSING and evidence_policy_enforced() and _unbacked_reason(raw, report_only):
        # An approving review of a diff is not proof it works (rule 49:
        # exercise the real artifact; screenshots for UI changes). Without
        # that the task waits for a person; unbacked_note() explains why.
        return None
    checked, defects, fixed = _step_lines(steps)
    if report_only and _only_reported(raw):
        checked.append("The report was reviewed; no file was changed")
    ui_checked, ui_evidence = _ui_lines(raw)
    checked += ui_checked
    for key in ("security", "correctness"):
        if judge.get(key):
            checked.append(f"Judge {key} review: {judge[key]}")
    evidence = ui_evidence + [f"Commit {c}" for c in (raw.get("commits") or [])][:10]
    if raw.get("pr_url"):
        evidence.append(f"Pull request {raw['pr_url']}")
    evidence += [f"PR blocker: {b}" for b in (raw.get("pr_blockers") or [])]
    defects += [f"Not proven: {claim}. Show the evidence, or remove the claim." for claim in unproven]
    if verdict == "FAIL" and judge.get("notes"):
        defects.append(f"Judge: {judge['notes']}")
    return TaskVerification(
        verdict=verdict,
        verifier="agent:judge",
        checked=checked,
        defects_found=defects,
        fixed=fixed,
        evidence=evidence,
        notes=str(judge.get("notes") or "")[:4000],
    )


EVIDENCE_VERIFIER = "verifier:evidence"
HIGH_RISK_TAG = "risk:high-change"
MAX_TAGS = 20  # per task; tasks.models enforces it


def evidence_policy_enforced() -> bool:
    """Read the live ``VERIFICATION_POLICY_ENFORCED`` control; default on."""
    try:
        from packages.config import settings

        return bool(getattr(settings, "verification_policy_enforced", True))
    except Exception:
        log.warning("verification policy control unreadable; enforcing it", exc_info=True)
        return True


_VERDICT_RANK = {"VERIFIED": 0, "INCONCLUSIVE": 1, "BLOCKED": 2, "FAILED": 3}


def evidence_decision(raw: dict[str, Any] | None) -> tuple[str, dict[str, Any]] | None:
    """(verdict, report) from a run's evidence report, or None when the run has none.

    The stored report is validated and its verdict recomputed from the run's
    own steps and judge; the stricter of the two wins, so an edited verdict
    cannot loosen anything. A report that is unreadable, or not bound to the
    run's contract, is INCONCLUSIVE. Never raises.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("verification_report"), dict):
        return None
    try:
        return _decide_evidence(raw)
    except Exception as exc:  # noqa: BLE001 - a broken record is not evidence, and must not crash the gate
        log.warning("evidence report unusable: %s", type(exc).__name__)
        return "INCONCLUSIVE", {"reasons": [f"evidence report unusable: {type(exc).__name__}"]}


def _decide_evidence(raw: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    from agent.verification_contract import VerificationContract
    from agent.verification_evidence import EvidenceReport, build_report, check_binding

    unbound = check_binding(raw["verification_report"], raw.get("verification_contract"))
    if unbound:
        return "INCONCLUSIVE", {"reasons": [unbound]}
    stored = EvidenceReport.model_validate(raw["verification_report"]).model_dump()
    contract = VerificationContract.model_validate(raw["verification_contract"])
    steps = raw.get("steps") if isinstance(raw.get("steps"), list) else []
    judge = raw.get("judge") if isinstance(raw.get("judge"), dict) else {}
    again = build_report(contract, steps=steps, judge=judge,
                         time_budget_exceeded=bool(raw.get("time_budget_exceeded")),
                         ui_gap=_ui_proof_gap(raw)).model_dump()
    pick = again if _VERDICT_RANK[again["verdict"]] > _VERDICT_RANK[stored["verdict"]] else stored
    if pick is again:
        again = {**again, "report_id": stored["report_id"], "source_revision": stored["source_revision"]}
        pick = again
    return pick["verdict"], pick


def _evidence_line(report: dict[str, Any], verdict: str) -> str:
    rev = str(report.get("source_revision") or "uncommitted")[:12]
    return (f"Evidence report {str(report.get('report_id') or '?')[:12]}: {verdict}, "
            f"{len(report.get('checks') or [])} check(s), contract "
            f"{report.get('contract_fingerprint', '?')} v{report.get('contract_version', '?')}, revision {rev}")


def apply_evidence(legacy: TaskVerification | None, raw: dict[str, Any] | None) -> TaskVerification | None:
    """Combine the reviewer's verdict with the evidence decision; never loosen it.

    * FAILED evidence turns an approval into FAIL (the approval contradicts the
      evidence) and adds its classified defects to a FAIL. With no usable
      review at all, FAILED evidence alone is a FAIL.
    * BLOCKED or INCONCLUSIVE evidence withholds an approval: the task waits
      for a person, with ``unbacked_note`` saying why.
    * VERIFIED evidence leaves the reviewer's verdict as it is.
    """
    decided = evidence_decision(raw) if evidence_policy_enforced() else None
    if decided is None:
        return legacy
    verdict, report = decided
    line = _evidence_line(report, verdict)
    defects = [f"[{f.get('kind')}] {f.get('message')}" for f in report.get("findings") or [] if isinstance(f, dict)]
    if legacy is None:
        # No usable review, but the checks prove the work is broken: FAIL sends it
        # back through the bounded rework cycle (rework_or_park) with the defects.
        if verdict != "FAILED":
            return None
        return TaskVerification(verdict="FAIL", verifier=EVIDENCE_VERIFIER, defects_found=defects,
                                evidence=[line], checked=_checked_lines(report))
    if verdict == "FAILED":
        note = "" if not legacy.passed else "The reviewer approved, but the executed checks contradict it. "
        return legacy.model_copy(update={
            "verdict": "FAIL",
            "verifier": legacy.verifier if not legacy.passed else EVIDENCE_VERIFIER,
            "defects_found": _clip(legacy.defects_found + defects),
            "evidence": _clip(legacy.evidence + [line]),
            "notes": (note + legacy.notes)[:4000],
        })
    if verdict != "VERIFIED" and legacy.passed:
        return None
    return legacy.model_copy(update={"evidence": _clip(legacy.evidence + [line])})


def _checked_lines(report: dict[str, Any]) -> list[str]:
    return [f"Ran {c.get('check_id')} ({c.get('command') or c.get('strategy')}): {c.get('status')}"
            for c in report.get("checks") or [] if isinstance(c, dict)]


def _evidence_note(raw: dict[str, Any] | None) -> str | None:
    decided = evidence_decision(raw) if evidence_policy_enforced() else None
    if decided is None or decided[0] in {"VERIFIED", "FAILED"}:
        return None
    verdict, report = decided
    why = "; ".join(str(r)[:200] for r in (report.get("reasons") or [])[:3]) or "missing evidence"
    return (f"The reviewing agent approved the change, but the evidence report is {verdict} ({why}), "
            "so it is not verified yet (rule 49). Check the result yourself.")


def approval_reason(raw: dict[str, Any] | None) -> str | None:
    """Why a verified result still needs a person's approval (high risk), or None.

    Verification is not authorization: a high-risk change (auth, secrets,
    governance, deployment) that passed every check still waits: for the review
    autopilot while full autonomy is on, for a person while it is off.
    """
    decided = evidence_decision(raw) if evidence_policy_enforced() else None
    if decided is None or not decided[1].get("requires_human_approval"):
        return None
    return "High-risk change verified; a person must approve it before it is done"


def tag_high_risk(task: Any) -> None:
    """Tag *task* high-risk. A full task gives up its last tag: one with 21 cannot be read back."""
    tags = list(task.tags or [])
    if HIGH_RISK_TAG not in tags:
        if len(tags) >= MAX_TAGS:
            log.info("Task %s: dropped tag %s to make room for %s", task.task_id, tags[MAX_TAGS - 1], HIGH_RISK_TAG)
        task.tags = [*tags[:MAX_TAGS - 1], HIGH_RISK_TAG]


def hold_for_approval(task: Any, reason: str, *, actor: str) -> None:
    """Park a verified high-risk task in review.

    While full autonomy is off, the review autopilot skips any task tagged ``risk:*``
    (``_is_outward_facing``), so tagging it keeps the decision with a person.
    """
    from tasks.models import TaskStatus

    tag_high_risk(task)
    task.status = TaskStatus.IN_REVIEW
    task.review_reason = reason
    task.pending_agent_run = False
    task.add_log(f"Held for approval by {actor}: {reason}", event_type="status_changed",
                 actor=actor, task_status=TaskStatus.IN_REVIEW)


def verification_required() -> bool:
    """Read the live ``TASK_VERIFICATION_REQUIRED`` control; default on."""
    try:
        from packages.config import settings

        return bool(getattr(settings, "task_verification_required", True))
    except Exception:
        log.warning("verification control unreadable; enforcing rule 49", exc_info=True)
        return True


def has_passing_verdict(task: Any) -> bool:
    """True when the task carries a PASS or PASS+NOTES report."""
    v = getattr(task, "verification", None)
    return bool(v is not None and getattr(v, "verdict", None) in PASSING)


def settle_success(task: Any, raw_result: dict[str, Any] | None, *, actor: str) -> None:
    """Mark a successful run DONE only if an independent verdict allows it.

    For code paths that set ``task.status`` directly instead of going through
    ``TaskWorkflowService.transition``. Attaches the judge's report when the run
    produced one; without a PASS the task waits in review with that reason.
    """
    from tasks.models import TaskStatus

    # Only this run's verdict counts: a verdict already on the task is about
    # earlier work (these paths re-run tasks without going through transition).
    task.verification, note = task_verdict(task, raw_result)
    if not verification_required() or has_passing_verdict(task):
        hold = approval_reason(raw_result) if has_passing_verdict(task) else None
        if hold:
            hold_for_approval(task, hold, actor=actor)
            return
        task.status = TaskStatus.DONE
        return
    if task.verification is not None:  # FAIL
        status, reason, message = rework_or_park(task, actor)
        task.status = status
        task.review_reason = reason
        task.pending_agent_run = status is TaskStatus.IN_PROGRESS
        task.add_log(message, event_type="status_changed", actor=actor, task_status=status)
        return
    task.status = TaskStatus.IN_REVIEW
    task.review_reason = WAITING_REASON
    task.pending_agent_run = False
    task.add_log(
        f"Not marked done by {actor}: {note or WAITING_REASON}",
        event_type="status_changed",
        actor=actor,
        task_status=TaskStatus.IN_REVIEW,
    )


MAX_AUTO_REWORK = 2


def _automatic_failures(task: Any) -> int:
    """Verification failures since a person last acted on the task."""
    n = 0
    for entry in reversed(list(getattr(task, "execution_log", []) or [])):
        if is_human_actor(getattr(entry, "actor", None)):
            break
        if getattr(entry, "event_type", "") == "review_autopilot_requeued":
            break  # the review autopilot's fresh run gets a fresh rework budget
        if getattr(entry, "event_type", "") == "verification_failed":
            n += 1
    return n


def rework_or_park(task: Any, actor: str) -> tuple[Any, str | None, str]:
    """A FAIL verdict sends the work back to the agents, with the defects as a
    comment the next run reads, up to MAX_AUTO_REWORK times in a row; after
    that it is FAILED, with the defects as its error, instead of looping
    forever. Work a verifier failed never parks in review: the review lane is
    for decisions only a person can make (operator, 2026-10-15). FAILED tasks
    are retried by the dispatcher's capped, cooled-down reconciler.

    Returns (status, review_reason, log message).
    """
    from tasks.models import TaskComment, TaskStatus

    verdict = task.verification
    prior = _automatic_failures(task)
    log.info("Verification FAIL for %s (%s): %s", getattr(task, "task_id", "?"), verdict.verifier,
             " | ".join(d[:200] for d in (verdict.defects_found or [])[:3]) or (verdict.notes or "")[:300])
    problems = "\n".join(f"- {d}" for d in (verdict.defects_found or [])) or f"- {verdict.notes or 'No detail given'}"
    task.comments.append(TaskComment(
        author=verdict.verifier,
        body=f"Independent verification failed. Fix these, then it will be checked again:\n{problems}",
    ))
    task.add_log(
        f"Independent verification FAILED ({verdict.verifier})",
        event_type="verification_failed",
        actor=actor,
        task_status=task.status,
        metadata={"defects_found": verdict.defects_found[:10]},
    )
    if prior + 1 <= MAX_AUTO_REWORK:
        return TaskStatus.IN_PROGRESS, None, f"Verification failed; sent back for rework (attempt {prior + 1} of {MAX_AUTO_REWORK})"
    reason = f"Failed independent verification {prior + 1} times in a row"
    task.error_message = f"{reason}:\n{problems}"[:4000]
    return TaskStatus.FAILED, None, reason
