"""tasks/pr_upkeep.py — verified pull requests of the agency reach master without a person.

master takes only branches that are up to date, so every merge leaves the other open pull
requests behind, and as each adds a line at the top of the changelogs they conflict as well.
With full autonomy on, the review autopilot calls :func:`keep_mergeable` on every pass. It
takes one step for the oldest pull request that needs one:

* behind: merge master into its branch;
* in conflict only over the changelogs or the graph report: the same, keeping both entries;
* any other conflict: the task goes back to the agent (at most twice);
* ready, but not merged for a while (the merge gate could not reach this server): post the
  verdict once more, which starts the gate again;
* updated by us: verify the new commit again, because a verdict counts for one commit only;
* finished without any verdict: verify it, because the merge gate never takes it otherwise;
* held up by open comments of review bots: resolve those the verifier judged (tasks/review_threads.py).

Before that, tasks/merged_work.py finishes the tasks whose pull request was merged, and
tasks/pr_cleanup.py closes the pull requests that nothing will ever merge.

A pull request that already waits in GitHub's merge queue is taken out before it is updated:
GitHub would merge the new commit as soon as its checks are green, with nobody having verified it.
How often a pull request was verified is counted from its own comments, so a restart does not
start over, and after ``_MAX_ROUNDS`` it is left to a person.

It never merges anything. That stays with .github/scripts/autonomy_merge.py, which wants a
passing verdict for the newest commit, green checks and no protected file.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import yaml

from tasks.models import Task, TaskStatus

log = logging.getLogger("qwen-proxy")

_ROOT = Path(__file__).resolve().parents[1]
_HEADING = "## [Unreleased]"
CHANGELOGS = ("CHANGELOG.md", "docs/changelog.md")
_REPORT = "graphify-out/GRAPH_REPORT.md"  # generated: master's version will do
_VERDICT = re.compile(r"^[ \t*_\-]*verdict\W", re.IGNORECASE | re.MULTILINE)
# The last lines tasks/independent_verifier.py::verdict_comment writes.
_PASSED = re.compile(r"\nVerified-head: ([0-9a-f]{40})\nVerdict: PASS(?:\+NOTES)?\s*\Z")
_FAILED = re.compile(r"\nVerified-head: ([0-9a-f]{40})\nVerdict: FAIL\s*\Z")
_DONE_SCAN = 500
_MAX_CHECKS = 3
_FILES_LIMIT = 300  # GitHub lists no more in a comparison
_checked: dict[str, int] = {}
_WAIT_FOR_MERGE_S = 900.0
_WAIT_FOR_CHECKS_S = 3600.0  # after that a check that hangs no longer holds up the others
_MAX_ROUNDS = 10
_LEAVE_QUEUE = ("mutation($id:ID!){disablePullRequestAutoMerge(input:{pullRequestId:$id}){clientMutationId}}")


def may_merge_now() -> bool:
    """Whether verified pull requests may merge themselves at this moment (``/api/health`` says it).

    Off until this process has read the operator's stored switches: the default is on, and after a
    restart it would stand in for an "off" that could not be read yet.
    """
    from packages.config import control_overrides
    from packages.config.autonomy_limits import kill_switch_engaged
    from tasks.independent_verifier import full_autonomy

    return control_overrides._loaded_once and full_autonomy() and not kill_switch_engaged()


class GitHub:
    """The few GitHub calls needed here, for one repository."""

    def __init__(self, repo: str, token: str) -> None:
        self.repo, self.token = repo, token

    async def call(self, method: str, path: str, *, raw: bool = False, **kwargs: Any) -> Any:
        """One request; ``/graphql`` is GitHub's other API, every other path belongs to the repository."""
        if method != "GET" and path != "/graphql" and not may_merge_now():  # /graphql only ever stops a merge
            raise ValueError("full autonomy was switched off")
        headers = {"Authorization": f"token {self.token}",
                   "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json"}
        async with httpx.AsyncClient(timeout=20.0) as client:
            base = "" if path == "/graphql" else f"/repos/{self.repo}"
            resp = await client.request(method, f"https://api.github.com{base}{path}", headers=headers, **kwargs)
        resp.raise_for_status()
        return resp.text if raw else resp.json()

    async def pages(self, path: str, **params: str) -> list[Any]:
        found: list[Any] = []
        for page in range(1, 11):
            items = await self.call("GET", path, params={**params, "per_page": 100, "page": page})
            found += items
            if len(items) < 100:
                return found
        raise ValueError(f"too many entries at {path}")


def passing_verdicts(comments: list[dict[str, Any]], owner: str) -> list[tuple[str, dict[str, Any]]]:
    """(commit, comment) for each pass of our verifier, oldest first.

    Empty when the latest verdict is not a pass, or says that a person has to merge.
    """
    found: list[tuple[str, dict[str, Any]]] = []
    latest = False
    for comment in comments:
        body = str(comment.get("body") or "").replace("\r\n", "\n")
        if str((comment.get("user") or {}).get("login") or "").lower() != owner.lower() or not _VERDICT.search(body):
            continue
        match = _PASSED.search(body)
        latest = bool(match) and "\nSelf-merge: off\n" not in body
        if match:
            found.append((match[1], comment))
    return found if latest else []


def _may_verify(comments: list[dict[str, Any]], owner: str, head: str) -> bool:
    """Whether a pull request without a pass may be checked: no verdict yet, or our own on an older commit."""
    given = [c for c in comments if _VERDICT.search(str(c.get("body") or ""))]
    if not given:
        return True
    last = _FAILED.search(str(given[-1]["body"]).replace("\r\n", "\n"))
    by_us = str((given[-1].get("user") or {}).get("login") or "").lower() == owner.lower()
    return bool(last) and by_us and last[1] != head and len(given) <= _MAX_ROUNDS


def protected(files: set[str]) -> bool:
    """Whether a person has to merge a change of *files* (config/autonomy.yaml)."""
    paths = yaml.safe_load((_ROOT / "config" / "autonomy.yaml").read_text(encoding="utf-8"))["protected_paths"]
    for name in (f.lower() for f in files):
        for entry in (p.lower() for p in paths):
            if name == entry.rstrip("/") or (entry.endswith(("/", ".")) and name.startswith(entry)):
                return True
    return False


def _entries(lines: list[str]) -> list[list[str]] | None:
    """*lines* as whole changelog entries ("- " and what belongs to it); None when there is anything else."""
    found: list[list[str]] = []
    for line in lines:
        if line.startswith("- "):
            found.append([line])
        elif line.startswith("#") or (line.strip() and not found):
            return None  # a heading would take in the entries of others that follow it
        elif found:
            found[-1].append(line)
    for entry in found:
        while not entry[-1].strip():
            entry.pop()
    return found


def _stands_in(entry: list[str], lines: list[str]) -> bool:
    """Whether the whole *entry*, and nothing more, is already among *lines*."""
    for at in range(len(lines) - len(entry) + 1):
        after = lines[at + len(entry):][:1]
        if lines[at:at + len(entry)] == entry and (not after or not after[0].strip() or after[0][0] in "-#"):
            return True
    return False


def add_entry(old: str, ours: str, master: str) -> str | None:
    """*master* with the entries *ours* added to *old* on top of Unreleased; None when it did more than add."""
    before, after, now = old.splitlines(), ours.splitlines(), master.splitlines()
    start = 0
    while start < min(len(before), len(after)) and before[start] == after[start]:
        start += 1
    end = 0
    while end < min(len(before), len(after)) - start and before[-1 - end] == after[-1 - end]:
        end += 1
    if start + end != len(before) or _HEADING not in now or _HEADING not in after[:start]:
        return None
    if any(line.startswith("## ") for line in after[after.index(_HEADING) + 1:start]):
        return None  # added to an old release
    entries = _entries(after[start:len(after) - end])
    if not entries:
        return None
    new = [line for entry in entries if not _stands_in(entry, now) for line in entry]
    at = now.index(_HEADING) + 1
    newline = "\r\n" if "\r\n" in master else "\n"
    return newline.join([*now[:at], *new, *now[at:]]) + newline


def _overlaps(ours: set[str], theirs: list[dict[str, Any]], added: set[str]) -> bool:
    """Whether both sides changed a file, one made a folder of the other's file, or master moved a folder we add to."""
    changed = {n for f in theirs for n in (f["filename"], f.get("previous_filename")) if n}
    special = {*CHANGELOGS, _REPORT}
    if (ours & changed) - special:
        return True
    if any(a.startswith(b + "/") or b.startswith(a + "/") for a in ours for b in changed):
        return True
    left = {f["previous_filename"].rpartition("/")[0] for f in theirs if f.get("previous_filename")} - {""}
    return any(name.startswith(folder + "/") for name in added for folder in left)


async def _merge_by_hand(gh: GitHub, pr: dict[str, Any], files: list[dict[str, Any]], names: set[str]) -> bool:
    """Merge master into *pr* when they collide only in the changelogs or the report; False otherwise."""
    head, base = pr["head"]["sha"], pr["base"]["ref"]
    master = await gh.call("GET", f"/commits/{base}")
    old = (await gh.call("GET", f"/compare/{master['sha']}...{head}"))["merge_base_commit"]["sha"]
    theirs = (await gh.call("GET", f"/compare/{old}...{master['sha']}")).get("files") or []
    if len(theirs) >= _FILES_LIMIT:
        return False
    if _overlaps(names, theirs, {f["filename"] for f in files if f["status"] != "modified"}):
        return False
    changed, special = {f["filename"] for f in theirs}, {*CHANGELOGS, _REPORT}
    tree = await gh.call("GET", f"/git/trees/{head}", params={"recursive": "1"})
    if tree.get("truncated"):
        return False
    modes = {e["path"]: e["mode"] for e in tree["tree"]}
    entries: list[dict[str, Any]] = []
    for f in files:
        name = f["filename"]
        if name in special and name in changed:
            continue
        if f.get("previous_filename") and f["status"] == "renamed":
            entries.append({"path": f["previous_filename"], "mode": "100644", "type": "blob", "sha": None})
        entries.append({"path": name, "mode": modes.get(name, "100644"), "type": "blob",
                        "sha": None if f["status"] == "removed" else f["sha"]})
    for name in CHANGELOGS:
        if name in names and name in changed:
            texts = [await gh.call("GET", f"/contents/{name}", raw=True, params={"ref": ref})
                     for ref in (old, head, master["sha"])]
            text = add_entry(*texts)
            if text is None:
                return False
            entries.append({"path": name, "mode": modes.get(name, "100644"), "type": "blob", "content": text})
    made = await gh.call("POST", "/git/trees", json={"base_tree": master["commit"]["tree"]["sha"], "tree": entries})
    commit = await gh.call("POST", "/git/commits", json={
        "message": f"Merge {base} into {pr['head']['ref']}", "tree": made["sha"], "parents": [head, master["sha"]]})
    # Not forced: a push that arrived meanwhile is refused here, not overwritten.
    await gh.call("PATCH", f"/git/refs/heads/{pr['head']['ref']}", json={"sha": commit["sha"], "force": False})
    return True


async def required_results(gh: GitHub, base: str, sha: str) -> dict[str, str]:
    """'failed', 'running' or 'passed' on commit *sha* for each check *base* requires; 'missing' without a run."""
    branch = await gh.call("GET", f"/branches/{base}")
    wanted = set(((branch.get("protection") or {}).get("required_status_checks") or {}).get("contexts") or [])
    runs = await gh.call("GET", f"/commits/{sha}/check-runs", params={"per_page": 100})
    latest: dict[str, dict[str, Any]] = {}
    # A name can appear twice: skipped by one trigger, really run by another. The real run counts.
    for run in sorted(runs["check_runs"], key=lambda r: (r["conclusion"] != "skipped", r["id"])):
        latest[run["name"]] = run
    return {name: _ended(latest[name]) if name in latest else "missing" for name in wanted}


def _ended(run: dict[str, Any]) -> str:
    if run["status"] != "completed":
        return "running"
    return "passed" if run["conclusion"] in ("success", "neutral", "skipped") else "failed"


async def _required_checks(gh: GitHub, pr: dict[str, Any]) -> str:
    """'failed', 'running' or 'passed' for the checks master requires."""
    results = set((await required_results(gh, pr["base"]["ref"], pr["head"]["sha"])).values())
    if "failed" in results:
        return "failed"
    return "passed" if results <= {"passed"} else "running"


async def _send_back(store: Any, workflow: Any, task: Task, problem: str) -> bool:
    from tasks import review_autopilot as ra
    from tasks.verification import TaskVerification

    verdict = TaskVerification(verdict="FAIL", verifier=ra.ACTOR, defects_found=[problem])
    return await ra._save_if_unchanged(store, task, ra._send_back(workflow, verdict))


async def _verify_again(store: Any, workflow: Any, task: Task, number: int, head: str) -> str | None:
    """Check commit *head*; the verifier posts the verdict on the pull request."""
    from tasks import independent_verifier as iv
    from tasks.review_autopilot import _RecordedRun
    from tasks.verification import verification_from_run

    if _checked.get(head, 0) >= _MAX_CHECKS:
        return None
    _checked[head] = _checked.get(head, 0) + 1
    run = await iv.verify(task, _RecordedRun(task))
    verdict = verification_from_run(run)
    if run is None or run.get("verifier_gap") or verdict is None:
        return f"#{number}: could not be verified again yet"
    if verdict.passed:
        return f"#{number}: verified"
    await _send_back(store, workflow, task, "The pull request was checked again: "
                     + ("; ".join(verdict.defects_found or []) or verdict.notes or "the verifier did not pass it"))
    return f"#{number}: did not pass, sent back"


async def _verify_first(gh: GitHub, store: Any, workflow: Any, task: Task, pr: dict[str, Any]) -> str | None:
    """Verify a finished pull request that nobody looked at.

    The internal agent's runs are judged inside the run, so they could end as Done while their
    pull request had no verdict on it, and the merge gate waits for one.
    """
    if await _required_checks(gh, pr) != "passed":
        return None
    return await _verify_again(store, workflow, task, pr["number"], pr["head"]["sha"])


async def _settle_threads(gh: GitHub, store: Any, workflow: Any, task: Task, number: int, head: str,
                          verdict: dict[str, Any]) -> str | None:
    """Open review comments block the merge: resolve those of bots that *verdict* covered, judge newer ones."""
    from tasks.independent_verifier import JUDGED_LINE
    from tasks.review_threads import settle

    if not may_merge_now():
        return None
    lines = str(verdict.get("body") or "").splitlines()
    judged = {seen for line in lines if line.startswith(JUDGED_LINE) for seen in line[len(JUDGED_LINE):].split()}
    done = await settle(gh.repo, number, gh.token, judged)
    if done == "unjudged":
        return await _verify_again(store, workflow, task, number, head)
    return f"#{number}: review comments resolved after the verifier judged them" if done else None


async def _ask_to_merge(gh: GitHub, number: int, passes: list[dict[str, Any]]) -> str | None:
    """Post the same verdict again, once per commit: a new comment starts the merge gate, which decides as before."""
    from tasks.store import _ts_to_float

    if len(passes) > 1:
        return None
    comment = passes[0]
    if time.time() - _ts_to_float(comment.get("created_at")) < _WAIT_FOR_MERGE_S:
        return f"#{number}: waiting for the merge"
    await gh.call("POST", f"/issues/{number}/comments", json={"body": comment["body"]})
    return f"#{number}: asked for the merge again"


async def _stop_merge(gh: GitHub, pr: dict[str, Any]) -> None:
    await gh.call("POST", "/graphql", json={"query": _LEAVE_QUEUE, "variables": {"id": pr["node_id"]}})


async def _leave_queue(gh: GitHub, pr: dict[str, Any]) -> None:
    """Take *pr* out of GitHub's merge queue; raises when it is still in it or was pushed to meanwhile."""
    path = f"/pulls/{pr['number']}"
    if pr.get("auto_merge"):
        await _stop_merge(gh, pr)
    now = await gh.call("GET", path)
    if now.get("auto_merge") or now["state"] != "open" or now["head"]["sha"] != pr["head"]["sha"]:
        raise ValueError("still queued to merge, or changed meanwhile")


async def _update(gh: GitHub, pr: dict[str, Any], files: list[dict[str, Any]], names: set[str]) -> str | None:
    """Merge master into *pr*, outside the merge queue; None when they really conflict.

    The merge gate can queue the old commit between our look and the update, and GitHub would keep
    the new one queued, so the queue is looked at again afterwards.
    """
    await _leave_queue(gh, pr)
    try:
        return await _bring_up_to_date(gh, pr, files, names)
    finally:
        if (await gh.call("GET", f"/pulls/{pr['number']}")).get("auto_merge"):
            await _stop_merge(gh, pr)


async def _bring_up_to_date(gh: GitHub, pr: dict[str, Any], files: list[dict[str, Any]], names: set[str]) -> str | None:
    number, base = pr["number"], pr["base"]["ref"]
    if pr["mergeable_state"] == "dirty":
        if not await _merge_by_hand(gh, pr, files, names):
            return None
        return f"#{number}: updated with {base}, both changelog entries kept"
    await gh.call("PUT", f"/pulls/{number}/update-branch", json={"expected_head_sha": pr["head"]["sha"]})
    return f"#{number}: updated with {base}"


async def _hanging(gh: GitHub, head: str) -> bool:
    """Whether the checks of *head* had more than enough time."""
    made = (await gh.call("GET", f"/commits/{head}"))["commit"]["committer"]["date"]
    return time.time() - datetime.fromisoformat(made.replace("Z", "+00:00")).timestamp() > _WAIT_FOR_CHECKS_S


async def _changed_files(gh: GitHub, number: int) -> tuple[list[dict[str, Any]], set[str]]:
    """The changed files of pull request *number*, and their names, old ones included."""
    files = await gh.pages(f"/pulls/{number}/files")
    return files, {n for f in files for n in (f["filename"], f.get("previous_filename")) if n}


async def _step(gh: GitHub, store: Any, workflow: Any, task: Task, number: int, owner: str) -> str | None:
    """What was done for pull request *number*; None when the next one may be looked at."""
    pr = await gh.call("GET", f"/pulls/{number}")
    if pr["state"] == "open" and pr.get("auto_merge") and protected((await _changed_files(gh, number))[1]):
        await _leave_queue(gh, pr)  # queued before the protected file was added, whatever its verdict
        return f"#{number}: taken out of the merge queue, it changes a protected file"
    comments = await gh.pages(f"/issues/{number}/comments")
    verdicts, head = passing_verdicts(comments, owner), pr["head"]["sha"]
    if pr["state"] != "open" or len({sha for sha, _ in verdicts}) > _MAX_ROUNDS:
        return None
    if not verdicts and not _may_verify(comments, owner, head):
        return None
    files, names = await _changed_files(gh, number)
    if protected(names):
        return None
    if not verdicts:
        return await _verify_first(gh, store, workflow, task, pr)
    passed = verdicts[-1][0]
    if passed != head:
        parents = [p["sha"] for p in (await gh.call("GET", f"/commits/{head}"))["parents"]]
        if len(parents) == 2 and parents[0] == passed:
            if pr.get("auto_merge"):  # queued in the moment we updated it
                await _leave_queue(gh, pr)
            return await _verify_again(store, workflow, task, number, head)
        return None
    state = pr.get("mergeable_state")
    checks = await _required_checks(gh, pr)
    if checks == "failed":
        return None
    if state == "blocked":  # for more than one reason, perhaps
        compared = await gh.call("GET", f"/compare/{pr['base']['ref']}...{head}")
        state = "behind" if compared.get("behind_by") else state
    if state in ("behind", "dirty"):
        if done := await _update(gh, pr, files, names):
            return done
        await _send_back(store, workflow, task, "The pull request conflicts with newer changes on master. "
                         "Do the change again on the current code.")
        return f"#{number}: conflicts with master, sent back"
    if state == "blocked" and checks == "passed":
        return await _settle_threads(gh, store, workflow, task, number, head, verdicts[-1][1])
    if state in ("clean", "unstable") and checks == "passed" and not pr.get("auto_merge"):
        return await _ask_to_merge(gh, number, [comment for sha, comment in verdicts if sha == head])
    # Updating another one now would only be undone by this one's merge.
    waiting = (checks == "running" or state in (None, "unknown")) and not await _hanging(gh, head)
    return f"#{number}: waiting for its checks" if waiting else None


async def _finished_with_pr(store: Any, repo: str) -> dict[int, list[Task]]:
    """Done tasks by the pull request of *repo* that their report names."""
    from tasks.independent_verifier import find_pull_request
    from tasks.review_autopilot import _RecordedRun

    found: dict[int, list[Task]] = {}
    for task in await store.list_all(status=TaskStatus.DONE, limit=_DONE_SCAN):
        pr = find_pull_request(_RecordedRun(task))
        if pr and pr[0].lower() == f"https://github.com/{repo}".lower():
            found.setdefault(pr[1], []).append(task)
    return found


def _task_of(pr: dict[str, Any], named_by: list[Task]) -> Task | None:
    """The task that opened *pr*: the one its branch is named after, for a report can also just mention it."""
    from tasks.independent_verifier import pr_is_from_task

    may_be = [task for task in named_by if pr_is_from_task(pr, task)]
    branch = str(pr["head"]["ref"])
    if branch.startswith("agent/task-task_"):  # packages/runs/side_effects.py::task_branch_name
        may_be = [task for task in may_be if branch.startswith(f"agent/task-{task.task_id}")]
    return may_be[0] if may_be else None


async def keep_mergeable(store: Any, workflow: Any, gh: GitHub | None = None) -> str | None:
    """Take the next step for the agency's own verified pull requests; says what was done."""
    if not may_merge_now():
        return None
    if gh is None:
        from agent.agency import _gh_repo, _gh_token

        repo, token = _gh_repo(), _gh_token()
        if not repo or not token:
            return None
        gh = GitHub(repo, token)
    from tasks.merged_work import settle_one

    try:
        if settled := await settle_one(gh, store, workflow):
            log.info("Pull request upkeep: %s", settled)
            return settled
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        log.warning("Pull request upkeep: merged work not looked at: %s", type(exc).__name__)
    opened = [pr for pr in await gh.pages("/pulls", state="open", sort="created", direction="asc")
              if not pr.get("draft") and str(pr["head"]["ref"]).startswith("agent/")]
    if not opened:
        return None
    from tasks.pr_cleanup import close_one

    if closed := await close_one(gh, store, opened):
        return closed
    tasks = await _finished_with_pr(store, gh.repo)
    for pr in opened:
        task = _task_of(pr, tasks.get(pr["number"], []))
        if task is None:
            continue
        try:
            done = await _step(gh, store, workflow, task, pr["number"], gh.repo.split("/")[0])
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            log.warning("Pull request upkeep: #%s skipped: %s", pr["number"], type(exc).__name__)
            continue
        if done:
            log.info("Pull request upkeep: %s", done)
            return done
    return None
