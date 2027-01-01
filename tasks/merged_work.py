"""tasks/merged_work.py — a task whose own pull request was merged is finished, not run again.

A pull request can pass its checks and be merged after its task went back into the queue: a check
failed first, somebody fixed the pull request, and master has the change. Nothing told the task, so
agents did the same work again (2026-12-31: a task ran twice more in the hours after its merge).

``tasks/pr_upkeep.py`` calls :func:`settle_one` on every pass. The proof is the one the merge gate
accepts: the owner's latest verdict on the pull request is a pass and names the commit that was
merged. A task that a person commented on or retried after the merge is left alone, because they
want more than what was merged; so is one that failed a check after it, or has a newer pull request open.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any

import httpx

from tasks.models import Task, TaskStatus

log = logging.getLogger("qwen-proxy")

ACTOR = "system:merged-work"
_OPEN = (TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.IN_REVIEW, TaskStatus.BLOCKED, TaskStatus.FAILED)
# As .github/scripts/verifier_verdict.py reads them.
_VERDICT = re.compile(r"^[ \t*_\-]*verdict\W{0,4}[:\-]\W{0,4}(?P<word>PASS\+NOTES|PASS|FAIL)\b(?P<rest>[^\n]*)",
                      re.IGNORECASE | re.MULTILINE)
_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,}).*?(?:^[ \t]*\1|\Z)", re.MULTILINE | re.DOTALL)  # to the end when unclosed
_HEAD = re.compile(r"^Verified-head:\s*([0-9a-f]{40})\s*$", re.MULTILINE)
_SHA = re.compile(r"\b[0-9a-f]{40}\b")
_MAX_LOOKUPS = 20  # pull requests per pass
_AGAIN_SOON_S, _AGAIN_S = 600.0, 6 * 3600.0
_next_look: dict[str, float] = {}  # by task  # so that the same ones do not use up every pass


class _LookSoon(ValueError):
    """A pull request that may be merged any minute."""


def _passed_verdict(comments: list[dict[str, Any]], owner: str, head: str) -> str | None:
    """The owner's latest verdict when it is a pass for commit *head*; None otherwise."""
    latest: tuple[str, str | None] | None = None
    for comment in comments:
        if str((comment.get("user") or {}).get("login") or "").lower() != owner.lower():
            continue
        body = _FENCE.sub("", str(comment.get("body") or "").replace("\r\n", "\n"))
        if found := list(_VERDICT.finditer(body)):
            named, heads = _SHA.search(found[-1]["rest"]), _HEAD.findall(body)
            latest = found[-1]["word"].upper(), named[0] if named else (heads[-1] if heads else None)
    return latest[0] if latest and latest[0].startswith("PASS") and latest[1] == head else None


def _wanted_again(task: Task, merged_at: float) -> bool:
    """Whether a person did something with *task*, or it failed a check, after the merge."""
    from tasks.store import _ts_to_float
    from tasks.verification import is_human_actor

    return (any((is_human_actor(c.author) or c.body.startswith("Independent verification failed"))
                and _ts_to_float(c.created_at) > merged_at for c in task.comments)
            or any(is_human_actor(e.actor) and _ts_to_float(e.timestamp) > merged_at for e in task.execution_log))


def _finish(workflow: Any, task: Task, url: str, verdict: str, head: str) -> None:
    from tasks.verification import TaskVerification

    why = f"Finished: its pull request {url} was verified and merged"
    if task.status is not TaskStatus.IN_PROGRESS:
        workflow.transition(task, TaskStatus.IN_PROGRESS, actor=ACTOR, message=why, pending_agent_run=False)
    # After the step above, which retires an older verdict.
    task.verification = TaskVerification(verdict=verdict, verifier=ACTOR, evidence=[f"{url} merged at {head}"],
                                         checked=["The verdict on the pull request names the commit that was merged"])
    workflow.transition(task, TaskStatus.DONE, actor=ACTOR, message=why)
    task.error_message = None


def _is_of(pr: dict[str, Any], task: Task, goals: set[str]) -> bool:
    """Whether *task* opened *pr*. A copied report names it too, but the branch names its own task."""
    from tasks.pr_cleanup import _is_its_own

    branch, own = str(pr["head"]["ref"]), f"agent/task-{task.task_id}"
    if branch.startswith("agent/task-task_") and branch != own and not branch.startswith(f"{own}-"):
        return False
    return _is_its_own(pr, goals)


async def _merged(gh: Any, task: Task, named: dict[int, set[str]]) -> tuple[dict[str, Any], str] | None:
    """The newest merged pull request of a task, with its verdict; raises while a newer one is open."""
    for number in sorted(named, reverse=True):
        pr = await gh.call("GET", f"/pulls/{number}")
        if not _is_of(pr, task, named[number]):
            continue
        if pr["state"] == "open":
            raise _LookSoon
        if pr.get("merged_at"):
            comments = await gh.pages(f"/issues/{number}/comments")
            verdict = _passed_verdict(comments, gh.repo.split("/")[0], pr["head"]["sha"])
            return (pr, verdict) if verdict else None
    return None


async def _settle(gh: Any, store: Any, workflow: Any, task_id: str, known: set[int], pr: dict[str, Any],
                  verdict: str) -> bool:
    """Save the task as done under its run claim: no agent has it, and none can take it meanwhile."""
    from tasks.run_lease import claim_task_run, release_task_run

    if not await claim_task_run(store, task_id):
        return False  # an agent works on it at this moment
    try:
        return await _save_done(gh, store, workflow, task_id, known, pr, verdict)
    finally:
        await release_task_run(store, task_id)


async def _save_done(gh: Any, store: Any, workflow: Any, task_id: str, known: set[int], pr: dict[str, Any],
                     verdict: str) -> bool:
    from tasks.approval_notice import awaits_execution_approval
    from tasks.pr_cleanup import _opened_by
    from tasks.store import _ts_to_float

    task, version = await store.get_with_version(task_id)
    if task is None or task.status not in _OPEN or _wanted_again(task, _ts_to_float(pr["merged_at"])):
        return False
    if task.status is TaskStatus.IN_PROGRESS and (not task.pending_agent_run or task.rerun_requested):
        return False  # its run ended or broke off without saving; the reconciler decides
    if awaits_execution_approval(task):
        return False  # parked for a person meanwhile
    if _opened_by(task, gh.repo).keys() - known:
        return False  # a run that ended meanwhile reported another pull request: look at that one too
    url = f"https://github.com/{gh.repo}/pull/{pr['number']}"
    _finish(workflow, task, url, verdict, pr["head"]["sha"])
    return await store.update_if(task, version)


async def settle_one(gh: Any, store: Any, workflow: Any) -> str | None:
    """Finish one open task whose own pull request was merged; says which."""
    from tasks.approval_notice import awaits_execution_approval
    from tasks.pr_cleanup import _reported

    lookups = 0
    for task, named in await _reported(store, gh.repo, _OPEN):
        if task.status not in _OPEN or awaits_execution_approval(task) or _next_look.get(task.task_id, 0) > time.time():
            continue
        if lookups >= _MAX_LOOKUPS:
            break
        lookups += len(named)
        _next_look[task.task_id] = time.time() + _AGAIN_S
        try:
            found = await _merged(gh, task, named)
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            _next_look[task.task_id] = time.time() + _AGAIN_SOON_S
            if not isinstance(exc, _LookSoon):
                log.warning("Merged work: #%s could not be read: %s", max(named), type(exc).__name__)
            continue
        if found and await _settle(gh, store, workflow, task.task_id, set(named), *found):
            return f"#{found[0]['number']} was merged: task {task.task_id} is done"
        if found:  # a run is going on, or somebody saved the task meanwhile
            _next_look[task.task_id] = time.time() + _AGAIN_SOON_S
    return None
