"""A company's code changes reach a pull request in the repository that company connected.

Before this, scheduled company tasks (the SEO audit) had no repository, so their edits were thrown
away; and the lookup by company id never awaited the store, so it found no repository either.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

import tasks.company_repo as cr
from models.company_graph import Company, RepoConnection
from tasks.models import Task
from tasks.service import TaskExecutionCoordinator, TaskWorkflowService, _company_ship_context
from tasks.store import TaskStore
from tasks.verification import REPORT_ONLY_TAG

STUB = "stub-gh-credential"
SEO = {"task_type": "scheduled", "source": "scheduler", "tags": ["company-agency", "company:c1", "seo"]}
OWN_REPO = "https://github.com/agency/own"


class _Store:
    def __init__(self, company=None, error: Exception | None = None) -> None:
        self.company, self.error, self.asked = company, error, []

    async def get_company(self, company_id: str):
        self.asked.append(company_id)
        if self.error:
            raise self.error
        return self.company


def _company(owner: str | None = "system", connected: bool = True, branch: str = "develop") -> Company:
    conn = RepoConnection(owner="acme", repo="shop.web", default_branch=branch) if connected else None
    return Company(id="c1", name="Acme", domain="acme.test", owner_id=owner, repo_connection=conn)


@pytest.fixture(autouse=True)
def _platform(monkeypatch):
    monkeypatch.setattr("packages.config.github_token.github_token", lambda: STUB)
    monkeypatch.setattr("agent.agency._gh_repo", lambda: "agency/own")
    monkeypatch.setattr("agent.agency._gh_token", lambda: STUB)


async def _context(task: Task, store: _Store, may_ship: bool = True) -> dict:
    tasks = TaskStore()
    coordinator = TaskExecutionCoordinator(store=tasks, workflow=TaskWorkflowService(store=tasks))
    repo = await _company_ship_context(task, store) if may_ship else None
    return coordinator._build_spec(task, None, may_ship=may_ship, company_repo=repo).context


def _task(**changes) -> Task:
    return Task(**{"owner_id": "system", "title": "t", **changes})


@pytest.mark.parametrize("changes", [
    SEO,
    {"tags": ["seo-audit", "company:c1"]},       # a delegated SEO finding
    {"company_id": "c1", "task_type": "issue"},
])
async def test_a_companys_changes_go_to_its_connected_repository(changes):
    store = _Store(_company())
    context = await _context(_task(**changes), store)
    assert store.asked == ["c1"]
    assert context["repo_url"] == "https://github.com/acme/shop.web" and context["base_branch"] == "develop"
    assert context["auto_commit"] is True and context["github_token"] == STUB and context["clone_required"]


@pytest.mark.parametrize("store", [
    _Store(_company(connected=False)), _Store(None), _Store(error=RuntimeError("store down")),
    _Store(_company(owner=None)),
])
async def test_without_a_usable_repository_nothing_is_pushed_anywhere(store):
    """Above all not to the agency's own repository."""
    for changes in (SEO, {"tags": ["company:c1"]}):
        context = await _context(_task(**changes), store)
        assert not {"repo_url", "auto_commit", "github_token"} & context.keys()


async def test_a_report_only_scan_gets_no_write_access():
    context = await _context(_task(**{**SEO, "tags": [*SEO["tags"], REPORT_ONLY_TAG]}), _Store(_company()))
    assert "auto_commit" not in context and "github_token" not in context


async def test_an_ordinary_users_company_never_gets_the_platform_token(monkeypatch):
    async def _not_platform(owner_id):
        return False

    monkeypatch.setattr("services.self_company._owner_is_platform", _not_platform)
    monkeypatch.setattr("tasks.service._owner_may_ship_code", _not_platform)
    assert await cr.company_ship_context("c1", _Store(_company(owner="user-7"))) == {}


async def test_an_admin_known_by_user_id_may_use_it(monkeypatch):
    async def _no(owner_id):
        return False

    async def _admin(owner_id):
        return owner_id == "id-of-an-admin"

    monkeypatch.setattr("services.self_company._owner_is_platform", _no)
    monkeypatch.setattr("tasks.service._owner_may_ship_code", _admin)
    assert (await cr.company_ship_context("c1", _Store(_company(owner="id-of-an-admin"))))["auto_commit"]


async def test_an_owner_whose_name_only_starts_with_system_may_not(monkeypatch):
    async def _no(owner_id):
        return False

    monkeypatch.setattr("services.self_company._owner_is_platform", _no)
    assert await cr.company_ship_context("c1", _Store(_company(owner="system@evil.test"))) == {}


async def test_an_ordinary_users_task_gets_no_write_access():
    context = await _context(_task(owner_id="user-7", tags=["company:c1"]), _Store(_company()), may_ship=False)
    assert "auto_commit" not in context and "github_token" not in context


async def test_no_token_or_switched_off_means_no_write_access(monkeypatch):
    from packages.config import settings

    with patch.object(settings, "self_repo_auto_commit_enabled", "false"):
        assert await cr.company_ship_context("c1", _Store(_company())) == {}
    monkeypatch.setattr("packages.config.github_token.github_token", lambda: "")
    assert await cr.company_ship_context("c1", _Store(_company())) == {}


async def test_the_agencys_own_work_still_ships_to_its_own_repository():
    store = _Store(_company())
    context = await _context(_task(task_type="scheduled", source="scheduler", tags=["agency", "dev"]), store)
    assert context["repo_url"] == OWN_REPO and context["auto_commit"] is True and store.asked == []


async def test_a_run_passes_the_company_repository_on(monkeypatch):
    """The real run looks the repository up, not only the helpers."""
    tasks, seen = TaskStore(), {}
    coordinator = TaskExecutionCoordinator(
        store=tasks, workflow=TaskWorkflowService(store=tasks), company_graph_store=_Store(_company()))
    build = coordinator._build_spec

    def _spy(*args, **kwargs):
        seen.update(build(*args, **kwargs).context)
        raise RuntimeError("stop here")

    monkeypatch.setattr(coordinator, "_build_spec", _spy)
    task = await tasks.create(_task(**SEO, pending_agent_run=True))
    try:
        await coordinator.execute(task.task_id)
    except RuntimeError:
        pass
    assert seen["repo_url"] == "https://github.com/acme/shop.web"


async def test_a_failed_clone_never_falls_back_to_the_agencys_code(monkeypatch, tmp_path):
    import runtimes.adapters.internal_agent as ia
    from runtimes.base import RuntimeExecutionError, TaskSpec

    async def _no_clone(*args):
        return None

    monkeypatch.setattr(ia, "clone_repo_workspace", _no_clone)
    monkeypatch.setattr("services.disk_guard.require_room", lambda: None)
    adapter = ia.InternalAgentAdapter.__new__(ia.InternalAgentAdapter)
    monkeypatch.setattr(adapter, "_create_worktree", lambda *a: pytest.fail("used the agency's code"), raising=False)
    context = {"repo_url": "https://github.com/acme/shop.web", "github_token": STUB, "clone_required": True}
    with pytest.raises(RuntimeExecutionError, match="Could not clone") as failed:
        await adapter._open_workspace(TaskSpec(task_id="t1", instruction="x", context=context), str(tmp_path))
    assert STUB not in str(failed.value)
