"""One-click fix ``clear_cooldowns`` works from the running server loop."""
from __future__ import annotations

import httpx
import pytest

import packages.ai.router as ai_router
import proxy
from services import shared_state


@pytest.fixture
async def post_fix(monkeypatch):
    """POST a fix to the real app, with in-memory shared state and a known key."""
    monkeypatch.setattr(shared_state, "_backend", shared_state._InMemoryBackend())
    monkeypatch.setitem(
        proxy.app.dependency_overrides,
        proxy.verify_api_key,
        lambda: proxy.AuthContext(key="k", email="e@example.com", department="d", key_id="kid", source="legacy"),
    )
    transport = httpx.ASGITransport(app=proxy.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

        async def _post(name: str) -> httpx.Response:
            return await client.post("/api/diagnostics/fix", json={"fix_name": name})

        yield _post


async def test_clear_cooldowns_fix_clears_them(post_fix):
    await shared_state.cooldown_set("provider:doc-a", 300)
    assert await ai_router.is_provider_on_cooldown("doc-a")

    response = await post_fix("clear_cooldowns")

    assert response.status_code == 200
    assert response.json() == {"action": "clear_cooldowns", "success": True}
    assert not await ai_router.is_provider_on_cooldown("doc-a")


async def test_clear_cooldowns_failure_hides_the_exception_text(monkeypatch, post_fix):
    async def refuse() -> None:
        raise RuntimeError("redis://:hunter2@cache.internal refused")

    monkeypatch.setattr(ai_router, "clear_cooldowns", refuse)

    response = await post_fix("clear_cooldowns")

    assert response.status_code == 400
    assert response.json() == {
        "action": "clear_cooldowns",
        "success": False,
        "error": "could not clear provider cooldowns",
    }


async def test_synchronous_and_unknown_fixes_still_answer(monkeypatch, post_fix):
    from handlers import diagnostics

    done = {"action": "restart_background", "success": True}
    monkeypatch.setitem(diagnostics.AVAILABLE_FIXES, "restart_background", lambda: done)

    assert (await post_fix("restart_background")).json() == done
    unknown = await post_fix("nope")
    assert unknown.status_code == 400
    assert "Unknown fix 'nope'" in unknown.json()["error"]
