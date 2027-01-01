"""Competitors, keywords and the news briefing of a company (services/market_watch.py)."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

import agent.web_reach as web_reach
import services.company_graph_store as graph_store
from backend import market_api
from backend.company_api import get_company_access
from models.company_graph import Company
from services import market_watch


class _Reach:
    """Websites and the news, without a network."""

    def __init__(self) -> None:
        self.pages = {"rival.com": "<h1>Rival</h1>", "other.com": "<p>parked domain</p>"}
        self.feeds: dict[str, list[tuple[str, str]]] = {}
        self.queries: list[str] = []

    def safe_get(self, url):
        host = url.split("/")[2]
        if host not in self.pages:
            raise ValueError("refused")
        return SimpleNamespace(text=self.pages[host])

    def fetch_rss(self, url, limit):
        self.queries.append(url)
        for word, items in self.feeds.items():
            if word in url:
                return {"ok": True, "entries": [{"title": t, "url": u} for t, u in items][:limit]}
        return {"ok": False, "error": "no entries"}


@pytest.fixture()
def world(monkeypatch):
    w = SimpleNamespace(reach=_Reach(), answers={}, asked=[], broken=False, company=Company(
        id="c1", name="Acme", domain="acme.com", owner_id="u1", priorities=["Win larger customers"]))

    async def llm(system, user):
        w.asked.append(user)
        answer = w.answers["propose" if system is market_watch._PROPOSE else "brief"]
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else f"Sure:\n{json.dumps(answer)}"

    class Store:
        async def get_company(self, _id):
            return w.company

        async def update_company(self, company):
            if w.broken:
                raise RuntimeError("database down")
            w.company = company
            return company

        async def list_companies(self, limit):
            return [w.company]

    monkeypatch.setattr("services.agent_memory.service.default_llm", llm)
    monkeypatch.setattr(web_reach, "get_web_reach", lambda: w.reach)
    monkeypatch.setattr(graph_store, "get_company_graph_store", lambda: Store())
    monkeypatch.setattr(market_watch, "_collection", lambda: None)
    monkeypatch.setattr(market_watch, "_memory", {})
    monkeypatch.setattr(market_watch, "_running", set())
    w.answers["propose"] = {
        "competitors": [{"name": "Rival", "url": "https://www.rival.com/pricing", "why": "Same buyers"},
                        {"name": "Other", "url": "other.com"}, {"name": "Ghost", "url": "ghost.example"},
                        {"name": "Acme", "url": "acme.com"}, "junk"],
        "keywords": [{"keyword": "agent platforms"}, {"keyword": ""}, {"keyword": "Agent Platforms"}]}
    w.answers["brief"] = {"points": [
        {"news": 1, "text": "Rival cut its prices.", "action": "Compare prices"},
        {"news": 9, "text": "Made up"}, {"news": True, "text": "Also made up"}, {"text": "No source"}]}
    w.reach.feeds = {"Rival": [("Rival gets cheaper", "https://news.example/1"), ("Bad link", "javascript:x")],
                     "agent": [("rival gets cheaper", "https://news.example/2")]}
    return w


async def test_lists_and_briefing_come_from_checked_sources(world):
    await market_watch.refresh(world.company, suggest=True)
    (rival,), (word,) = world.company.intelligence_competitors, world.company.intelligence_keywords
    assert (rival["name"], rival["url"], rival["auto"]) == ("Rival", "https://rival.com", True)
    assert (word["keyword"], word["auto"], word["tracked"]) == ("agent platforms", True, True)
    assert "Win larger customers" in world.asked[0]
    view = await market_watch.view("c1")
    assert view["points"] == [{"text": "Rival cut its prices.", "action": "Compare prices",
                               "title": "Rival gets cheaper", "url": "https://news.example/1"}]
    assert [a["url"] for a in view["news"]] == ["https://news.example/1"]
    assert (view["running"], view["problem"]) == (False, "")


async def test_a_person_s_entries_stay_and_removed_ones_do_not_return(world):
    await market_watch.refresh(world.company, suggest=True)
    mine = {"id": "c-1", "name": "Mine", "url": "mine.com", "tracked": ["pricing"]}
    paused = {**world.company.intelligence_keywords[0], "auto": False, "tracked": False}
    world.company = world.company.model_copy(update={
        "intelligence_competitors": [mine], "intelligence_keywords": [paused]})
    await market_watch.refresh(world.company, suggest=True)
    await market_watch.refresh(world.company, suggest=True)
    assert world.company.intelligence_competitors == [mine]
    assert world.company.intelligence_keywords == [paused]


async def test_old_shop_defaults_and_outdated_suggestions_are_replaced(world):
    world.company = world.company.model_copy(update={"intelligence_keywords": [
        {"id": "k-default-1", "keyword": "AI shopping assistants", "tracked": True}]})
    await market_watch.refresh(world.company, suggest=True)
    world.answers["propose"] = {"competitors": [], "keywords": [{"keyword": "new topic"}]}
    await market_watch.refresh(world.company, suggest=True)
    assert [k["keyword"] for k in world.company.intelligence_keywords] == ["new topic"]


async def test_an_unsaved_suggestion_is_not_taken_for_removed(world):
    world.broken = True
    await market_watch.refresh(world.company, suggest=True)
    assert "could not be renewed" in (await market_watch.view("c1"))["problem"]
    world.broken = False
    await market_watch.refresh(world.company, suggest=True)
    assert [c["name"] for c in world.company.intelligence_competitors] == ["Rival"]


async def test_unchanged_news_is_not_briefed_again_and_failures_keep_the_old_briefing(world):
    await market_watch.refresh(world.company, suggest=True)
    asked = len(world.asked)
    await market_watch.refresh(world.company, suggest=False)
    assert len(world.asked) == asked
    world.reach.feeds = {}
    await market_watch.refresh(world.company, suggest=False)
    view = await market_watch.view("c1")
    assert "did not answer" in view["problem"] and view["points"]
    world.reach.feeds, world.answers["brief"] = {"Rival": [("New", "https://news.example/3")]}, "no json"
    await market_watch.refresh(world.company, suggest=False)
    view = await market_watch.view("c1")
    assert "could not be written" in view["problem"] and view["points"] and not view["running"]


async def test_the_briefing_is_kept_in_a_real_sqlite_file(world, monkeypatch, tmp_path):
    from packages.storage.sqlite import SQLiteStore

    database = SQLiteStore(str(tmp_path / "t.db"))
    monkeypatch.setattr(market_watch, "_collection", lambda: getattr(database, market_watch.COLLECTION))
    await market_watch.refresh(world.company, suggest=True)
    market_watch._memory.clear()
    assert len((await market_watch.view("c1"))["points"]) == 1
    await database.close()


async def test_a_company_is_refreshed_once_a_day_and_its_lists_once_a_week(world, monkeypatch):
    calls, clock = [], [0.0]

    async def refresh(company, *, suggest):
        calls.append(suggest)

    monkeypatch.setattr(market_watch, "refresh", refresh)
    monkeypatch.setattr(market_watch, "_last_tick", None)
    monkeypatch.setattr(market_watch.time, "monotonic", lambda: clock[0])
    now = time.time()
    for state in ({}, {}, {"news_at": now}, {"news_at": now - 90_000, "suggested_at": now - 90_000}):
        market_watch._memory["c1"] = state
        await market_watch.tick()
        clock[0] += 1800
    assert calls == [True, False]


async def test_the_api_starts_one_refresh_and_refuses_the_next(world, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    app = FastAPI()
    app.include_router(market_api.router)
    app.dependency_overrides[get_company_access] = lambda: world.company
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        assert (await client.get("/api/company/c1/market")).json()["points"] == []
        first = await client.post("/api/company/c1/market/refresh")
        assert (first.status_code, first.json()["running"]) == (202, True)
        for job in list(market_watch._jobs):
            await job
        assert (await client.get("/api/company/c1/market")).json()["points"][0]["url"] == "https://news.example/1"
        assert (await client.post("/api/company/c1/market/refresh")).status_code == 429
        monkeypatch.setattr(web_reach, "web_access_enabled", lambda: False)
        assert (await client.post("/api/company/c1/market/refresh")).status_code == 409


def test_the_market_endpoints_need_a_sign_in(client):
    assert client.get("/api/company/c1/market").status_code == 401
    assert client.post("/api/company/c1/market/refresh").status_code == 401
