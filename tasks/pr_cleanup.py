"""tasks/pr_cleanup.py — close the agency's own pull requests that nothing will ever merge.

A task that failed, was given up or was done again left its pull request open for good: nearly
all of the 60 agency pull requests closed unmerged in December 2026 were closed by a person. One
is now closed, with the reason as a comment, when

* its task was closed as Won't Do;
* its task failed and nothing picked it up again for a day;
* a later run of the same task opened a newer pull request that is open or merged;
* a check that master requires has failed on it for a day while master is fine.

Which task opened a pull request is never guessed from a link: the task's own run report has to
name it in its header, and the pull request has to state the same goal. One that somebody opened
again stays open, as do drafts and those labelled needs-human. The branch is kept.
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
_CLOSED = "Closed by the agency:"
# The header agent/loop.py::_build_report writes, and the goal agent/pr_gate.py::render_pr_body writes.
_REPORT = re.compile(
    r"\A## Goal: (?P<goal>.+?)\n\*\*Applied steps:\*\* [^\n]*\n(?:\*\*(?:Failed steps|Commits):\*\* [^\n]*\n)*"
    r"\*\*PR:\*\* https://github\.com/(?P<repo>[\w.-]+/[\w.-]+)/pull/(?P<number>\d+)\s*(?:\n|\Z)", re.DOTALL)


def _opened_by(task: Task, repo: str) -> dict[int, set[str]]:
    """Pull requests of *repo* that the run reports of *task* name, each with the goals stated."""
    found: dict[int, set[str]] = {}
    for text in (task.result or "", *(c.body or "" for c in task.comments)):
        match = _REPORT.match(text)
        if match and match["repo"].lower() == repo.lower():
            found.setdefault(int(match["number"]), set()).add(match["goal"].strip())
    return found


def _is_its_own(pr: dict[str, Any], goals: set[str]) -> bool:
    """Whether *pr*, on an agency branch, states one of *goals*."""
    body = str(pr.get("body") or "").replace("\r\n", "\n")
    return str(pr["head"]["ref"]).startswith("agent/") and any(f"## Goal\n{goal}\n" in body for goal in goals)


async def _reported(store: Any, repo: str, statuses: tuple[TaskStatus | None, ...] = (None,)
                    ) -> list[tuple[Task, dict[int, set[str]]]]:
    """Tasks that report pull requests, among the newest of each of *statuses* (None: of all)."""
    tasks = [t for s in statuses for t in await store.list_all(status=s, limit=_SCAN, include_log=False)]
    return [(task, named) for task in tasks if (named := _opened_by(task, repo))]


async def _replaced_by(gh: Any, number: int, named: dict[int, set[str]]) -> int | None:
    """The newer pull request of the same task that is open or merged."""
    for newer in sorted((n for n in named if n > number), reverse=True):
        pr = await gh.call("GET", f"/pulls/{newer}")
        if (pr["state"] == "open" or pr.get("merged_at")) and _is_its_own(pr, named[newer]):
            return newer
    return None


async def _red_for_a_day(gh: Any, pr: dict[str, Any]) -> bool:
    """Whether a required check has failed on *pr* for a day while master is fine.

    Some required checks only run on pull requests, so master never has all of them.
    """
    from tasks.pr_upkeep import required_results

    commit = await gh.call("GET", f"/commits/{pr['head']['sha']}")
    made = datetime.fromisoformat(commit["commit"]["committer"]["date"].replace("Z", "+00:00")).timestamp()
    if time.time() - made < _GIVE_UP_AFTER_S:
        return False
    base = pr["base"]["ref"]
    red = {n for n, ended in (await required_results(gh, base, pr["head"]["sha"])).items() if ended == "failed"}
    if not red:
        return False
    master = await required_results(gh, base, (await gh.call("GET", f"/commits/{base}"))["sha"])
    # Without a run on master the check is blamed only when the others say that master is fine.
    only_on_prs = set(master.values()) == {"passed", "missing"}
    return any(master[name] == "passed" or (master[name] == "missing" and only_on_prs) for name in red)


async def _why_close(gh: Any, pr: dict[str, Any], task: Task, named: dict[int, set[str]]) -> str | None:
    from tasks.store import _ts_to_float

    if newer := await _replaced_by(gh, pr["number"], named):
        return f"a later run of the same task opened #{newer}"
    if task.status is TaskStatus.WONT_DO:
        return "its task was closed as Won't Do"
    if task.status is TaskStatus.FAILED and time.time() - _ts_to_float(task.updated_at) > _GIVE_UP_AFTER_S:
        return "its task failed and was not picked up again for a day"
    if task.status is TaskStatus.DONE and await _red_for_a_day(gh, pr):
        return "a required check has failed on it for a day, and nothing is working on it"
    return None


async def _was_reopened(gh: Any, number: int) -> bool:
    """Whether the agency closed it before: somebody wants it open."""
    return any(str(c.get("body") or "").startswith(_CLOSED) for c in await gh.pages(f"/issues/{number}/comments"))


async def _close(gh: Any, number: int, why: str) -> None:
    # Closed first: the comment on one that is still open would read as "somebody reopened it".
    await gh.call("PATCH", f"/pulls/{number}", json={"state": "closed"})
    await gh.call("POST", f"/issues/{number}/comments", json={
        "body": f"{_CLOSED} {why}. The branch is kept. Reopen it and the agency will not close it again."})


async def close_one(gh: Any, store: Any, opened: list[dict[str, Any]]) -> str | None:
    """Close the oldest of the *opened* pull requests that is dead; says which and why."""
    from tasks.independent_verifier import pr_is_from_task

    reported = await _reported(store, gh.repo)
    for pr in opened:
        number = pr["number"]
        owners = [(t, named) for t, named in reported
                  if number in named and pr_is_from_task(pr, t) and _is_its_own(pr, named[number])]
        if len(owners) != 1 or _NEEDS_HUMAN in {label["name"] for label in pr.get("labels") or []}:
            continue
        try:
            why = await _why_close(gh, pr, *owners[0])
            if not why or await _was_reopened(gh, number):
                continue
            await _close(gh, number, why)
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            log.warning("Pull request cleanup: #%s skipped: %s", number, type(exc).__name__)
            continue
        log.info("Pull request cleanup: closed #%s: %s", number, why)
        return f"#{number}: closed, {why}"
    return None
