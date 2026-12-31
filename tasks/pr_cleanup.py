"""tasks/pr_cleanup.py — close the agency's own pull requests that nothing will ever merge.

A task that failed, was given up or was done again left its pull request open for good: of the
60 agency pull requests closed unmerged in December 2026, a person had to close nearly all. One
is now closed, with the reason as a comment, when

* its task was closed as Won't Do;
* its task failed and nothing picked it up again for a day;
* a later run of the same task opened a newer pull request that is open or merged;
* a check that master requires, and passes itself, has failed on it for a day.

Only pull requests that a task's own report names are touched, never a draft or one labelled
needs-human. The branch stays, so a closed one can be reopened.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from typing import Any

import httpx

from tasks.models import Task, TaskStatus

log = logging.getLogger("qwen-proxy")

_SCAN = 1000
_GIVE_UP_AFTER_S = 24 * 3600.0
_NEEDS_HUMAN = "needs-human"
# How agent/loop.py names the pull request a run opened, in its summary and its report.
_OPENED = re.compile(r"\bPR:(?:\*\*)? https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")


def _opened_by(task: Task, repo: str) -> set[int]:
    """Numbers of the pull requests of *repo* that the runs of *task* report to have opened."""
    texts = [task.result or "", *(c.body or "" for c in task.comments)]
    return {int(m[2]) for text in texts for m in _OPENED.finditer(text) if m[1].lower() == repo.lower()}


async def _owners(store: Any, repo: str) -> dict[int, list[tuple[Task, set[int]]]]:
    found: dict[int, list[tuple[Task, set[int]]]] = {}
    for task in await store.list_all(limit=_SCAN, include_log=False):
        numbers = _opened_by(task, repo)
        for number in numbers:
            found.setdefault(number, []).append((task, numbers))
    return found


async def _is_replaced(gh: Any, number: int, numbers: set[int], opened: set[int]) -> int | None:
    """The newer pull request of the same task that is open or merged."""
    for newer in sorted((n for n in numbers if n > number), reverse=True):
        if newer in opened or (await gh.call("GET", f"/pulls/{newer}")).get("merged_at"):
            return newer
    return None


async def _red_for_a_day(gh: Any, pr: dict[str, Any]) -> bool:
    """Whether a required check has failed on *pr* for a day while master passes them all."""
    from tasks.pr_upkeep import _required_checks

    made = (await gh.call("GET", f"/commits/{pr['head']['sha']}"))["commit"]["committer"]["date"]
    age = time.time() - datetime.fromisoformat(made.replace("Z", "+00:00")).timestamp()
    if age < _GIVE_UP_AFTER_S or await _required_checks(gh, pr) != "failed":
        return False
    master = (await gh.call("GET", f"/commits/{pr['base']['ref']}"))["sha"]
    return await _required_checks(gh, {**pr, "head": {"sha": master}}) == "passed"


async def _why_close(gh: Any, pr: dict[str, Any], task: Task, numbers: set[int], opened: set[int]) -> str | None:
    from tasks.store import _ts_to_float

    if newer := await _is_replaced(gh, pr["number"], numbers, opened):
        return f"a later run of the same task opened #{newer}"
    if task.status is TaskStatus.WONT_DO:
        return "its task was closed as Won't Do"
    if task.status is TaskStatus.FAILED and time.time() - _ts_to_float(task.updated_at) > _GIVE_UP_AFTER_S:
        return "its task failed and was not picked up again for a day"
    if task.status is TaskStatus.DONE and await _red_for_a_day(gh, pr):
        return "a required check has failed on it for a day, and nothing is working on it"
    return None


async def close_one(gh: Any, store: Any, opened: list[dict[str, Any]]) -> str | None:
    """Close the oldest of the *opened* pull requests that is dead; says which and why."""
    from tasks.independent_verifier import pr_is_from_task

    owners, open_now = await _owners(store, gh.repo), {pr["number"] for pr in opened}
    for pr in opened:
        may_be = [(t, n) for t, n in owners.get(pr["number"], []) if pr_is_from_task(pr, t)]
        if len(may_be) != 1 or _NEEDS_HUMAN in {label["name"] for label in pr.get("labels") or []}:
            continue
        try:
            why = await _why_close(gh, pr, *may_be[0], open_now)
            if not why:
                continue
            await gh.call("POST", f"/issues/{pr['number']}/comments", json={
                "body": f"Closed by the agency: {why}. The branch is kept, so this can be reopened."})
            await gh.call("PATCH", f"/pulls/{pr['number']}", json={"state": "closed"})
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            log.warning("Pull request cleanup: #%s skipped: %s", pr["number"], type(exc).__name__)
            continue
        log.info("Pull request cleanup: closed #%s: %s", pr["number"], why)
        return f"#{pr['number']}: closed, {why}"
    return None
