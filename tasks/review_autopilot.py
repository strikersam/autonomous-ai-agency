"""tasks/review_autopilot.py — a verifier clears the review queue instead of a person.

The operator asked for this: tasks waiting on them ("To be approved" before a
run, "Review" after one) had become the agency's bottleneck. Each pass, gated
by the live ``AGENCY_REVIEW_AUTOPILOT`` control (default on):

1. **Before a run.** Every task parked at the approval gate (CEO triage takes
   its share first) is read by a reviewer model, including ones created gated:
   the operator asked for all of them. It is approved unless it is
   sloppy: vague, contradictory, not actionable, inventing names or URLs, or
   asking for something destructive or irreversible. A declined task stays
   for the person, with the reviewer's reason as a comment, and is not asked
   about again.
2. **After a run.** A task in review whose run already holds a passing verdict
   is marked done. One that links a pull request is checked by the
   independent verifier (tests or document checks in E2B, screenshots,
   reviewer model); a PASS marks it done. When that check itself cannot run,
   the task is checked again on later passes, up to three times. One with
   neither is sent back for one fresh run, which the agent loop's judge will
   verify; this also clears the tasks the 2026-10-11
   "diff unavailable" judge bug parked.

   An idea from outside whose approved report ends in "NOT USEFUL: <why>" is
   closed as Won't Do with that reason; it is never marked done.

With ``AGENCY_FULL_AUTONOMY`` on (operator, 2026-12-26) nothing here waits for a person:
an idea judged USEFUL is sent back to be built, a pull request the verifier fails goes back
to the agent with the findings (up to twice), and an idea of the agency's own that the
reviewer declines is closed as Won't Do, unless a person added or commented on it. A declined
task that a person asked for goes back to that person. Off: a useful idea and a declined task wait.

Work that may spend money is never approved to run here. While full autonomy is off, neither is
work that touches secrets, deletes data or faces outward (deploy, release, external writes), and
outward-facing work that has run stays in review. Every decision is logged on the task.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from tasks.approval_notice import nobody_was_told, request_token
from tasks.directive_dedupe import LLM_DIRECTIVE_TAG
from tasks.independent_verifier import full_autonomy
from tasks.models import Task, TaskComment, TaskStatus, discussion
from tasks.service import (
    TaskExecutionCoordinator, TaskWorkflowService, _is_hard_limit, _is_outward_facing, _is_spending,
    by_a_person, only_a_person_may_approve, reviewer_decides,
)
from tasks.store import TaskStore, get_task_store

log = logging.getLogger("qwen-proxy")

ACTOR = "agent:verifier"
DECLINED = "review_autopilot_declined"
REQUEUED = "review_autopilot_requeued"
BUILD = "review_autopilot_build"
HELD = "review_autopilot_held"
APPROVED_TO_BUILD = "The evaluation is approved. Build it now"  # tasks/portfolio_intake.py waits for it
# Tasks the agency made up itself. Not "ceo_direct": those come from GitHub issues, which people write.
_AGENCY_SOURCES = frozenset({"portfolio", "trend", "automated_scan"})
UNANSWERED = "review_autopilot_unanswered"
_MAX_UNANSWERED = 3
_PLAN_CHECKS_PER_PASS = 20
_RUN_CHECKS_PER_PASS = 2
_REQUEUES_PER_PASS = 5
_MESSAGES_PER_PASS = 5  # switching autonomy off must not send a hundred messages at once
_GATE_SECONDS = 300  # one plan check can take three minutes; finished work must not wait for twenty of them
_SCAN = 200
_MAX_PAGES = 25
_PR_RE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")

_PLAN_PROMPT = (
    "You approve tasks for an autonomous software agency before they run. A person "
    "used to do this and became the bottleneck. APPROVE unless the task is sloppy: "
    "too vague to act on or to tell when it is done, self-contradictory, inventing "
    "URLs, names or identifiers, or asking for something destructive or "
    "irreversible (deleting data or branches, force-pushing, spending money, "
    "revealing or handing out credentials, contacting people outside the team). Ordinary "
    "work is fine: taking a secret out of the code, fixing how a setting is read, deleting "
    "stale files, a release or a deploy of finished work. Respond with ONLY "
    "a JSON object with keys: verdict (APPROVED or REJECTED) and notes (one or two "
    "sentences a person can act on)."
)


@dataclass
class AutopilotResult:
    """What one pass decided."""

    approved: int = 0
    declined: int = 0
    completed: int = 0
    requeued: int = 0
    failed: int = 0
    sent_back: int = 0
    wont_do: int = 0
    waiting: int = 0
    not_useful: int = 0
    notes: list[str] = field(default_factory=list)


def enabled() -> bool:
    """Whether the autopilot decides: its live ``AGENCY_REVIEW_AUTOPILOT`` control, and the CEO triage that starts it."""
    from packages.config import settings

    return bool(settings.agency_review_autopilot and settings.is_agency_auto_triage_enabled
                and settings.agency_auto_triage_every_polls > 0)


def agency_reviews(task: Task) -> bool:
    """Whether this autopilot decides about finished work in review, so nobody has to approve it.

    The same rules as ``_review_pass`` and ``_review_one``; the kill switch stops both.
    """
    from packages.config.autonomy_limits import kill_switch_engaged

    return (enabled() and not kill_switch_engaged() and not _unproven_spending(task)
            and (full_autonomy() or not (_is_outward_facing(task) or _proposal(task))))


def _unproven_spending(task: Task) -> bool:
    """Work that may spend money and was not verified: another run could pay twice, so a person decides.

    Not an evaluated idea: that run bought nothing. Not work with a pull request, which the verifier
    can check. Another run of either passes the approval gate, which asks again.
    """
    return (not (task.verification is not None and task.verification.passed) and _is_spending(task)
            and not _evaluation(task) and not _pull_request_linked(task))


def _logged(task: Task, event_type: str) -> bool:
    return any(e.event_type == event_type for e in task.execution_log)


def _a_retry(entry: Any) -> bool:
    return entry.event_type == "runtime_retry_reset" or (
        entry.event_type == "status_changed" and " for retry by " in entry.message)


def _own_idea(task: Task) -> bool:
    """An idea the agency had itself and no person added, commented on or acted on.

    Pressing Retry is no interest in the idea itself: "Retry all failed" does it to every task.
    """
    tags = task.tags or []
    by_ceo = task.source == "scheduler" and LLM_DIRECTIVE_TAG in tags
    if (task.source not in _AGENCY_SOURCES and not by_ceo) or "manual" in tags:
        return False
    if task.source == "portfolio" and "research" not in tags:
        return False  # from a bug issue, the roadmap or the sprint: somebody asked for it
    who = {*(c.author for c in task.comments), *(e.actor for e in task.execution_log if not _a_retry(e))}
    return not any(by_a_person(w, task) for w in who)


def _times(task: Task, event_type: str) -> int:
    """How often *event_type* happened since the task last ran."""
    n = 0
    for entry in reversed(task.execution_log):
        if entry.event_type == "execution_context":
            break
        n += entry.event_type == event_type
    return n


_CRON_NOTE = re.compile(r"Scheduled job fired from cron `[^`]*`\.\s*")  # of older tasks; most ran once


def _brief(task: Task) -> str:
    return "\n".join([
        f"Title: {task.title}",
        f"Type: {task.task_type or 'task'}  Priority: {getattr(task.priority, 'value', task.priority)}",
        f"Description:\n{_CRON_NOTE.sub('', task.description or '')[:3000]}",
        f"Instructions:\n{(task.prompt or '')[:3000]}",
        *(f"Comment by {c.author}:\n{c.body[:1500]}" for c in discussion(task)[-3:]),
    ])


async def _judge_plan(task: Task) -> dict[str, Any] | None:
    """The reviewer model's verdict on a task that has not run; None if none answered."""
    from agent.loop import _resolve_role_model
    from packages.ai.failover_client import failover_chat_completion
    from tasks.independent_verifier import _parse_json

    payload = {
        "model": _resolve_role_model("judge"),
        "messages": [{"role": "system", "content": _PLAN_PROMPT},
                     {"role": "user", "content": _brief(task)}],
        "stream": False,
    }
    for _ in range(2):
        try:
            fo = await failover_chat_completion(payload, timeout_sec=90.0)
        except Exception as exc:  # noqa: BLE001 - no model: leave the task, try next pass
            log.warning("Review autopilot: no reviewer model available: %s", exc)
            return None
        parsed = _parse_json(fo.text or "")
        if parsed:
            return parsed
    return None


Apply = Callable[[Task], None]


def _inputs(task: Task) -> tuple[Any, ...]:
    """What a decision about *task* was based on."""
    return (task.status, task.execution_approved, len(task.execution_log), len(task.comments), task.title,
            task.description, task.prompt, task.source, task.agent_id, sorted(task.tags or []))


async def _save_if_unchanged(store: TaskStore, seen: Task, apply: Apply) -> bool:
    """Apply a decision to the stored task only if nobody touched it meanwhile.

    Judging and verifying take minutes; a person may approve, reject or edit
    the task in that time. Their change wins: the decision is dropped.
    """
    fresh, version = await store.get_with_version(seen.task_id)
    if fresh is not None and _inputs(fresh) == _inputs(seen):
        apply(fresh)
        if await store.update_if(fresh, version):
            return True
    log.info("Review autopilot: %s changed while it was being checked; left as it is", seen.task_id)
    return False


def _decline(why: str, prefix: str) -> Apply:
    def apply(task: Task) -> None:
        task.comments.append(TaskComment(author=ACTOR, body=f"{prefix}: {why}"))
        task.add_log(f"Review autopilot left this for a person: {why}", event_type=DECLINED,
                     actor=ACTOR, task_status=task.status)
    return apply


async def _decide_gated(task: Task, workflow: TaskWorkflowService) -> tuple[str, Apply] | None:
    """The decision on one parked task, or None when no reviewer answered."""
    verdict = await _judge_plan(task)
    if verdict is None:
        return None
    notes = str(verdict.get("notes") or "")[:600]
    if not str(verdict.get("verdict", "")).upper().startswith("APPROVED"):
        if full_autonomy() and _own_idea(task) and str(verdict.get("verdict", "")).upper() == "REJECTED":
            return "wont_do", _close(workflow, f"The reviewer turned this idea down: {notes}")
        return "declined", _decline(notes, "Not approved automatically")

    def approve(t: Task) -> None:
        workflow.approve_execution(t, actor=ACTOR, approved=True)
        t.add_log(f"Approved by the review autopilot: {notes}", event_type="review_autopilot_approved",
                  actor=ACTOR, task_status=t.status)
    return "approved", approve


_asked_at: dict[str, float] = {}  # when this process last asked the reviewer about a parked task


async def _gate_pass(store: TaskStore, workflow: TaskWorkflowService, result: AutopilotResult) -> None:
    parked = await store.list_awaiting_approval(limit=_SCAN)
    todo = [t for t in parked if not only_a_person_may_approve(t)
            and not _logged(t, DECLINED) and not _logged(t, HELD)]
    # Those not asked about for longest first: with a slow reviewer every pass asked about the same two.
    todo.sort(key=lambda t: _asked_at.get(t.task_id, 0.0))
    for gone in _asked_at.keys() - {t.task_id for t in todo}:
        del _asked_at[gone]
    started = time.monotonic()
    for task in todo[:_PLAN_CHECKS_PER_PASS]:
        if time.monotonic() - started > _GATE_SECONDS:
            break
        _asked_at[task.task_id] = time.monotonic()
        try:
            decision = await _decide_gated(task, workflow)
            if decision and await _save_if_unchanged(store, task, decision[1]):
                setattr(result, decision[0], getattr(result, decision[0]) + 1)
                log.info("Review autopilot: %s %s", decision[0], task.task_id)
        except Exception:
            log.exception("Review autopilot: gate decision failed for %s", task.task_id)


def _ask_a_person(task: Task) -> None:
    task.review_reason = "\u23f8 Awaiting human approval before execution (requires_approval)."
    task.add_log("The reviewer does not decide about this; a person is asked.", event_type="approval_gate", actor=ACTOR,
                 task_status=task.status, metadata={"gate": "pre_execution", "token": request_token(task), "told": True})


async def _tell_pass(store: TaskStore, workflow: TaskWorkflowService, result: AutopilotResult) -> None:
    """Ask a person about each task parked for the reviewer who declined it, or no longer decides about it.

    A task is parked without a message while the reviewer decides. Switching full autonomy or this
    autopilot off, or a new comment about spending, ends that, so this pass also runs with the control off.
    """
    parked = await store.list_awaiting_approval(limit=_SCAN)
    waiting = [t for t in parked if nobody_was_told(t) and not reviewer_decides(t)]
    for task in waiting[:_MESSAGES_PER_PASS]:
        try:
            if await _save_if_unchanged(store, task, _ask_a_person):
                TaskExecutionCoordinator._notify_execution_gate(await store.get(task.task_id) or task)
        except Exception:
            log.exception("Review autopilot: could not ask a person about %s", task.task_id)


class _RecordedRun:
    """A finished task's stored output, in the shape the independent verifier reads."""

    def __init__(self, task: Task) -> None:
        texts = [task.result or ""] + [c.body for c in reversed(discussion(task))]  # the verifier takes the first link
        self.output = "\n".join(t for t in texts if t)
        self.metadata: dict[str, Any] = {}
        self.artifacts: list[Any] = []
        self.runtime_id = task.last_runtime_id or "runtime"


def _pull_request_linked(task: Task) -> bool:
    return bool(_PR_RE.search(_RecordedRun(task).output))


def _complete(workflow: TaskWorkflowService, message: str, verdict: Any = None) -> Apply:
    def apply(task: Task) -> None:
        if verdict is not None:
            task.verification = verdict
        workflow.transition(task, TaskStatus.DONE, actor=ACTOR, message=message)
    return apply


async def _verify_run(task: Task, workflow: TaskWorkflowService) -> tuple[str, Apply]:
    """Run the independent verifier on a finished task's PR; complete it on PASS."""
    from tasks import independent_verifier as iv
    from tasks.verification import unbacked_note, verification_from_run

    run = await iv.verify(task, _RecordedRun(task))
    verdict = verification_from_run(run)
    gap = "no reviewer answered" if run is None else str(run.get("verifier_gap") or "")
    if gap and _times(task, UNANSWERED) + 1 < _MAX_UNANSWERED:
        return "waiting", _ask_again(gap[:300])
    if verdict is not None and not verdict.passed and not gap and task.agent_id and full_autonomy():
        return "sent_back", _send_back(workflow, verdict)
    if verdict is None or not verdict.passed:
        why = (verdict.notes if verdict else gap or unbacked_note(run) or "the verifier gave no verdict")[:400]
        return "failed", _fail(workflow, f"The independent verifier did not pass it: {why}")
    verdict.verifier = ACTOR
    return "completed", _complete(workflow, "Verified and completed by the review autopilot", verdict)


def _send_back(workflow: TaskWorkflowService, verdict: Any) -> Apply:
    """The agent fixes what the verifier found; after the last allowed attempt the task fails."""
    from tasks.verification import rework_or_park

    def apply(task: Task) -> None:
        task.verification = verdict
        status, _, message = rework_or_park(task, ACTOR)
        again = status is TaskStatus.IN_PROGRESS
        if task.status is TaskStatus.DONE and not again:  # finished work is reopened before it can fail
            workflow.transition(task, TaskStatus.IN_PROGRESS, actor=ACTOR, message="Reopened: no longer passes")
        workflow.transition(task, status, actor=ACTOR, message=message, **({"pending_agent_run": True} if again else {}))
    return apply


def _ask_again(why: str) -> Apply:
    """The check itself could not run: the finished work waits for a later pass instead of being redone."""
    def apply(task: Task) -> None:
        task.add_log(f"Not checked yet, will be tried again: {why}", event_type=UNANSWERED,
                     actor=ACTOR, task_status=task.status)
    return apply


def _fail(workflow: TaskWorkflowService, why: str) -> Apply:
    """Work that failed or cannot be verified leaves the review lane (operator,
    2026-10-15); the dispatcher's capped reconciler retries FAILED tasks."""
    def apply(task: Task) -> None:
        task.error_message = why[:4000]
        workflow.transition(task, TaskStatus.FAILED, actor=ACTOR, message=f"Moved out of review: {why[:300]}")
    return apply


def _failed_verdict_reason(task: Task) -> str:
    v = task.verification
    defects = "; ".join((v.defects_found or [])[:3]) if v else ""
    return f"Verification failed: {defects or (v.notes if v else '') or 'no detail given'}"


_FOR_A_PERSON = re.compile(r"(?:,? or|\.)? check the (?:result|page) yourself(?=\.)", re.IGNORECASE)


def _why_unproven(task: Task) -> str:
    """Why the approval of the latest run did not count, as logged when it ended; else ``""``."""
    for entry in reversed(task.execution_log):
        if entry.event_type == "verification_unbacked":
            return _FOR_A_PERSON.sub("", entry.message)
        if entry.event_type == "execution_context":
            break
    return ""


def _requeue(workflow: TaskWorkflowService, why: str = "") -> Apply:
    """One fresh run, verified by the agent loop's judge.

    An approval to evaluate an idea is not one to build it: something risky goes back to the gate. When the report names something to build
    only a person may approve (``only_a_person_may_approve``), the task waits for one (``HELD``).
    *why* is what the last run left unproven; the next run reads it as a comment.
    """
    def apply(task: Task) -> None:
        task.add_log("Review autopilot sent this back for one fresh, verified run", event_type=REQUEUED,
                     actor=ACTOR, task_status=task.status)
        workflow.transition(task, TaskStatus.IN_PROGRESS, actor=ACTOR,
                            message="Re-run requested by the review autopilot", pending_agent_run=True)
        if _proposal(task) and (_is_hard_limit(task) or _is_outward_facing(task)):
            task.requires_approval, task.execution_approved = True, False
        if _proposal(task) and only_a_person_may_approve(task):
            task.add_log("Building this may spend money, touch secrets or delete data: a person has to approve it",
                         event_type=HELD, actor=ACTOR, task_status=task.status)
        if why:  # last: _proposal() reads the newest comment
            task.comments.append(TaskComment(author=ACTOR, body=(
                "The last run did not prove the work, so it does not count yet. Do the work that is missing and show "
                f"the proof: run the tests or checks and include their output.\nWhy it did not count: {why[:1500]}")))
    return apply


_ANSWER = re.compile(r"(?:(?:[-*+#]+|\d+[.)])[ \t]+)*[*_]*(NOT USEFUL|USEFUL)[*_]*:[*_]*[ \t]*(.+)")


def _evaluation(task: Task) -> str:
    """The findings of an outside idea's latest run when that run changed no files, else ''.

    Only the newest comment counts, so a person who answers the report keeps the task open. The
    findings are quoted by agent/judge_brief.py, and only a run that changed no files has them.
    """
    if task.source != "portfolio" or "research" not in task.tags:
        return ""
    said = discussion(task)[-1:]
    return said[0].body.partition("### Findings")[2] if said else ""


def _proposal(task: Task) -> bool:
    """Whether the latest run is an evaluation that names something to build, approved or not."""
    lines = (_ANSWER.fullmatch(line[1:].strip()) for line in _evaluation(task).splitlines() if line.startswith(">"))
    return any(m and m[1] == "USEFUL" for m in lines)


def _answer(task: Task) -> tuple[str, str]:
    """("NOT USEFUL", why) or ("USEFUL", what to build) when the approved report ends with it, else blanks."""
    if not _times(task, "verification_unbacked"):
        return "", ""
    quoted = [line[1:].strip() for line in _evaluation(task).splitlines() if line.startswith(">")]
    last = next((line for line in reversed(quoted) if line), "")
    answer = _ANSWER.fullmatch(last)
    return (answer[1], answer[2].rstrip(" *_")[:300]) if answer else ("", "")


def _build(workflow: TaskWorkflowService, what: str) -> Apply:
    """The idea is worth it: the next run builds what the evaluation named."""
    def apply(task: Task) -> None:
        _requeue(workflow)(task)  # reads the report, so before the comment below
        task.comments.append(TaskComment(author=ACTOR, body=(
            f"{APPROVED_TO_BUILD}, exactly this and nothing more, with tests:\nUSEFUL: {what}")))
        task.add_log("Judged useful; sent on to be built", event_type=BUILD, actor=ACTOR, task_status=task.status)
    return apply


def _close(workflow: TaskWorkflowService, message: str) -> Apply:
    def apply(task: Task) -> None:
        task.pending_agent_run = False
        workflow.transition(task, TaskStatus.WONT_DO, actor=ACTOR, message=message)
    return apply


async def _review_one(task: Task, workflow: TaskWorkflowService,
                      budget: dict[str, int]) -> tuple[str, Apply] | None:
    """The decision on one in-review task, or None to leave it for a later pass.

    Only a verified task is completed; one that failed verification, or still
    cannot be verified after its one fresh run, is moved to FAILED.
    """
    if task.verification is not None and task.verification.passed:
        return "completed", _complete(workflow, "Already verified; completed by the review autopilot")
    if task.verification is not None:
        return "failed", _fail(workflow, _failed_verdict_reason(task))
    if _logged(task, DECLINED):  # left in review by an earlier version of this pass
        return "failed", _fail(workflow, "The verifier could not pass it")
    # An evaluation changed nothing, so a pull request it links is another project's.
    answer, text = _answer(task)
    if answer == "NOT USEFUL":
        return "not_useful", _close(workflow, f"Evaluated, not useful for us: {text}")
    if answer and not _logged(task, BUILD):
        if not full_autonomy() or budget["requeues"] <= 0:
            return None
        budget["requeues"] -= 1
        return "requeued", _build(workflow, text)
    if _proposal(task) and not _logged(task, BUILD) and not full_autonomy():
        return None  # a fresh run could build it; a person decides
    if _pull_request_linked(task) and not _evaluation(task):
        if budget["runs"] <= 0:
            return None
        budget["runs"] -= 1
        return await _verify_run(task, workflow)
    if task.agent_id and not _logged(task, REQUEUED):
        if budget["requeues"] <= 0:
            return None
        budget["requeues"] -= 1
        return "requeued", _requeue(workflow, _why_unproven(task))
    why = "still unverified after a fresh run" if _logged(task, REQUEUED) else "nothing the verifier can check"
    return "failed", _fail(workflow, f"Could not be verified: {why}")


async def _reviewable(store: TaskStore) -> list[Task]:
    """Up to ``_SCAN`` finished tasks the agency may decide about, the newest first.

    Reads on past those a person decides about: they stay in review and would hide older ones.
    """
    found: list[Task] = []
    for n in range(_MAX_PAGES):
        page = await store.list_all(status=TaskStatus.IN_REVIEW, limit=_SCAN, offset=n * _SCAN)
        found += [t for t in page if not _unproven_spending(t) and (full_autonomy() or not _is_outward_facing(t))]
        if not page or len(found) >= _SCAN:
            break
    return found[:_SCAN]


async def _review_pass(store: TaskStore, workflow: TaskWorkflowService, result: AutopilotResult) -> None:
    budget = {"runs": _RUN_CHECKS_PER_PASS, "requeues": _REQUEUES_PER_PASS}
    for task in await _reviewable(store):
        try:
            decision = await _review_one(task, workflow, budget)
            if decision and await _save_if_unchanged(store, task, decision[1]):
                setattr(result, decision[0], getattr(result, decision[0]) + 1)
                log.info("Review autopilot: %s %s", decision[0], task.task_id)
        except Exception:
            log.exception("Review autopilot: review decision failed for %s", task.task_id)


async def _upkeep_pass(store: TaskStore, workflow: TaskWorkflowService, result: AutopilotResult) -> None:
    from tasks.pr_upkeep import keep_mergeable

    await keep_mergeable(store, workflow)


async def run_review_autopilot(store: TaskStore | None = None) -> AutopilotResult:
    """One pass over both queues; with the control off only the messages to a person. Never raises."""
    result = AutopilotResult()
    store = store or get_task_store()
    workflow = TaskWorkflowService(store=store)
    # Finished work first: it used to wait until every new idea had been judged.
    for step in (_review_pass, _gate_pass, _tell_pass, _upkeep_pass) if enabled() else (_tell_pass,):
        try:
            await step(store, workflow, result)
        except Exception:
            log.exception("Review autopilot: %s failed", step.__name__)
    counts = {k: v for k, v in vars(result).items() if k != "notes"}
    if any(counts.values()):
        log.info("Review autopilot: %s", " ".join(f"{k}={v}" for k, v in counts.items()))
    return result


_running: asyncio.Task | None = None


def schedule(store: TaskStore | None = None) -> None:
    """Start a pass in the background unless one is still running.

    Verifying a run can take minutes (E2B, tests, reviewer model); the
    dispatcher must keep picking up tasks meanwhile.
    """
    global _running
    if _running is not None and not _running.done():
        return
    _running = asyncio.get_running_loop().create_task(run_review_autopilot(store))
