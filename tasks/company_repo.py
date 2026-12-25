"""tasks/company_repo.py — where a company task's code changes go.

A company's work belongs in the repository that company connected, as a pull request. The scheduler
names the company only in a tag, so both the tag and ``Task.company_id`` count.

Every company shares the platform's one GitHub token. It is therefore only used for companies of the
platform itself or an admin: a user could otherwise connect any repository that token can write to.
"""
from __future__ import annotations

import logging
from typing import Any

from services.company_cleanup import company_id_from_tags

log = logging.getLogger("qwen-proxy")


def company_id_of(task: Any) -> str | None:
    """The company *task* works for, or None for the agency's own work."""
    return getattr(task, "company_id", None) or company_id_from_tags(getattr(task, "tags", None))


async def _may_use_platform_token(owner_id: str | None) -> bool:
    from services.self_company import _owner_is_platform
    from tasks.service import _owner_may_ship_code

    if not owner_id:  # _owner_is_platform takes a missing owner for the platform; write access needs one
        return False
    if await _owner_is_platform(owner_id):
        return True
    # Finds an admin by user id, which is what a company stores; the check above only by email. It also
    # accepts any name that starts with "system", which is too wide for a company's owner.
    return not owner_id.startswith("system") and await _owner_may_ship_code(owner_id)


async def company_ship_context(company_id: str, store: Any = None) -> dict[str, Any]:
    """The run context that turns this company's changes into a pull request in its repository.

    Empty when nothing may be pushed: no connected repository, no token, an owner who may not use the
    token, or shipping switched off (``SELF_REPO_AUTO_COMMIT_ENABLED``). Never raises.
    """
    try:
        from packages.config import settings
        from packages.config.github_token import github_token
        from services.repo_connection import GitHubPolicyProbe, delivery_branch

        if not settings.is_self_repo_auto_commit_enabled:
            return {}
        if store is None:
            from services.company_graph_store import get_company_graph_store

            store = get_company_graph_store()
        company = await store.get_company(company_id)
        conn = getattr(company, "repo_connection", None)
        token = github_token()
        if conn is None or not token:
            return {}
        if not await _may_use_platform_token(company.owner_id):
            log.info("Company %s: its owner may not use the platform's GitHub token", company_id)
            return {}
        return {
            "repo_url": f"https://github.com/{conn.owner}/{conn.repo}",
            "base_branch": await delivery_branch(conn, GitHubPolicyProbe(token)),
            "github_token": token,
            "auto_commit": True,
            "company_id": company_id,
            # Without the clone the run would work on a copy of the agency's own code.
            "clone_required": True,
        }
    except Exception as exc:  # noqa: BLE001 - the task still runs, without repository access
        log.warning("Company %s: repository lookup failed: %s", company_id, type(exc).__name__)
        return {}
