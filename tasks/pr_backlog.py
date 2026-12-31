"""tasks/pr_backlog.py — no new code work while the agency's open pull requests pile up.

New work was queued every hour, however many pull requests were still waiting. On 2026-12-28
alone 16 were opened and none merged. While ``AGENCY_MAX_OPEN_PRS`` (live control, 0 = no limit)
of them are open, the CEO and the portfolio queue nothing that would open another one. Fixing
failing tests and security problems goes on, as do reports, which open none.

A pull request that waits for a person (draft, or labelled needs-human) does not count, nor does
one opened more than three days ago: either could stop the agency until somebody looks.
"""
from __future__ import annotations

import logging
import time
from typing import Any

import httpx

log = logging.getLogger("qwen-proxy")

_WAITS_FOR_A_PERSON = "needs-human"
_PER_PAGE = 100
_COUNTS_FOR_S = 3 * 24 * 3600.0


def _counts(pr: dict[str, Any]) -> bool:
    from tasks.store import _ts_to_float

    return (str(pr["head"]["ref"]).startswith("agent/") and not pr.get("draft")
            and _WAITS_FOR_A_PERSON not in {label["name"] for label in pr.get("labels") or []}
            and time.time() - _ts_to_float(pr["created_at"]) < _COUNTS_FOR_S)


async def _open_agency_prs(repo: str, token: str) -> int:
    count = 0
    async with httpx.AsyncClient(timeout=15.0) as client:
        for page in range(1, 6):
            resp = await client.get(
                f"https://api.github.com/repos/{repo}/pulls",
                params={"state": "open", "per_page": _PER_PAGE, "page": page},
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            )
            resp.raise_for_status()
            found = resp.json()
            count += sum(1 for pr in found if _counts(pr))
            if len(found) < _PER_PAGE:
                break
    return count


async def at_capacity() -> bool:
    """Whether enough agency pull requests are open already. Unknown counts as no."""
    from agent.agency import _gh_repo, _gh_token
    from packages.config import settings

    limit, repo, token = settings.agency_max_open_prs, _gh_repo(), _gh_token()
    if not limit or not repo or not token:
        return False
    try:
        open_now = await _open_agency_prs(repo, token)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("Open pull requests could not be counted: %s", type(exc).__name__)
        return False
    if open_now < limit:
        return False
    log.info("Agency: %d pull requests are open (limit %d); no new code work is queued", open_now, limit)
    return True


def _can_wait(directive: Any) -> bool:
    """Not a report, a broken test or a security fix."""
    from tasks.verification import REPORT_ONLY_TAG

    return directive.priority > 2 and REPORT_ONLY_TAG not in (directive.tags or [])


async def within_capacity(directives: list[Any]) -> list[Any]:
    """The *directives* that may go out now: all of them, or only those that cannot wait."""
    if any(_can_wait(d) for d in directives) and await at_capacity():
        return [d for d in directives if not _can_wait(d)]
    return directives
