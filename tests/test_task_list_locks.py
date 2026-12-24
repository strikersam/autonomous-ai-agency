"""GET /api/tasks/: equal requests share one database read, different ones run side by side."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import tasks.api as tasks_api


class _SlowStore:
    """Reads the page for ``in_review`` only after the ``done`` page has started."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.done_started = asyncio.Event()

    async def _read(self, status) -> list:
        self.calls.append(status.value)
        if status.value == "done":
            self.done_started.set()
        else:
            await self.done_started.wait()
        await asyncio.sleep(0)
        return []

    async def list_all(self, *, status, **_kw) -> list:
        return await self._read(status)

    async def list_for_user(self, _owner, *, status, **_kw) -> list:
        return await self._read(status)


@pytest.mark.parametrize("role", ["admin", "user"])
async def test_a_slow_page_does_not_hold_up_another_and_equal_ones_are_read_once(monkeypatch, role):
    store = _SlowStore()
    monkeypatch.setattr(tasks_api, "_get_store", lambda _request: store)
    monkeypatch.setattr(tasks_api, "_LIST_ALL_CACHE", {})
    monkeypatch.setattr(tasks_api, "_LIST_USER_CACHE", {})
    user = SimpleNamespace(email=f"{role}@example.com", role=role)

    def page(status: str):
        return tasks_api.list_tasks(None, status=tasks_api.TaskStatus(status), priority=None, agent_id=None,
                                    tag=None, limit=50, offset=0, user=user)

    await asyncio.wait_for(asyncio.gather(page("in_review"), page("in_review"), page("done"), page("done")), 5)
    assert sorted(store.calls) == ["done", "in_review"]
    assert not tasks_api._LIST_LOCKS  # released locks do not pile up
