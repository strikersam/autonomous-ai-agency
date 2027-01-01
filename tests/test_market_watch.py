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
        self.error = market_watch._NO_NEWS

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
        return {"ok": False, "error": self.error}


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
    world.reach.feeds, world.reach.error = {}, "timeout"
    await market_watch.refresh(world.company, suggest=False)
    view = await market_watch.view("c1")
    assert "did not answer" in view["problem"] and view["points"]
    world.reach.feeds, world.answers["brief"] = {"Rival": [("New", "https://news.example/3")]}, "no json"
    await market_watch.refresh(world.company, suggest=False)
    view = await market_watch.view("c1")
    assert "could not be written" in view["problem"] and view["points"] and not view["running"]


@pytest.mark.parametrize("lists", ["intelligence_competitors", "intelligence_keywords"])
async def test_a_suggestion_a_person_took_over_and_removed_later_stays_away(world, lists):
    await market_watch.refresh(world.company, suggest=True)
    (entry,) = getattr(world.company, lists)
    world.company = world.company.model_copy(update={lists: [{**entry, "auto": False}]})
    await market_watch.refresh(world.company, suggest=True)
    world.company = world.company.model_copy(update={lists: []})
    for _ in range(2):
        await market_watch.refresh(world.company, suggest=True)
        assert getattr(world.company, lists) == []


async def test_nothing_is_lost_when_no_website_answers_or_the_model_proposes_nothing(world):
    await market_watch.refresh(world.company, suggest=True)
    before = (world.company.intelligence_competitors, world.company.intelligence_keywords)
    suggested = (await market_watch.view("c1"))["suggested_at"]
    world.reach.pages = {}
    world.answers["propose"]["competitors"] = [{"name": "New", "url": "new.com"}]
    await market_watch.refresh(world.company, suggest=True)
    view = await market_watch.view("c1")
    assert world.company.intelligence_competitors == before[0]
    assert "No competitor could be confirmed" in view["problem"] and view["suggested_at"] == suggested
    world.answers["propose"] = {}
    await market_watch.refresh(world.company, suggest=True)
    view = await market_watch.view("c1")
    assert "could not be renewed" in view["problem"] and view["suggested_at"] == suggested
    assert [k["keyword"] for k in world.company.intelligence_keywords] == [k["keyword"] for k in before[1]]


async def test_one_known_site_that_is_down_stays_while_a_new_one_is_added(world):
    await market_watch.refresh(world.company, suggest=True)
    world.reach.pages = {"new.com": "<title>New</title>"}
    world.answers["propose"]["competitors"].append({"name": "New", "url": "new.com"})
    await market_watch.refresh(world.company, suggest=True)
    assert [c["name"] for c in world.company.intelligence_competitors] == ["Rival", "New"]


@pytest.mark.parametrize("name, host, page, named", [
    ("北京发明", "shoes.com", "<h1>Shoes</h1>", False),
    ("北京发明", "shoes.com", "<h1>北京发明</h1>", True),
    ("--", "shoes.com", "<h1>Shoes</h1>", False),
    ("Ghostcorp", "ghostcorp.com", "<h1>ghostcorp.com is for sale</h1>", False),
    ("Ghostcorp", "ghostcorp.com", "<h1>Ghostcorp</h1> Buy this domain", False),
    ("Ghostcorp", "ghostcorp.com", "<p>Welcome to ghostcorp.com</p>", False),
    ("Booking.com", "booking.com", "<title>Booking.com | Hotels</title>", True),
    ("Booking.com", "booking.com", '<a href="https://www.booking.com/x">Hi</a> info@booking.com', False),
    ("Booking.com", "booking.com", '<meta property="og:site_name" content="Booking.com">', True),
    ("Crew AI", "crew.ai", "<title>Crew AI - agents for teams</title>", True),
    ("Crew AI", "crew.ai", "<title>crew.ai</title><h1>Welcome to crew.ai</h1>", False),
    ("Ghostcorp.com", "ghostcorp.com", "<title>ghostcorp.com. Coming soon</title>", False),
    ("Ghostcorp.com", "ghostcorp.com", "<h1>404: ghostcorp.com could not be found</h1>", False),
    ("Ghostcorp.com", "ghostcorp.com", '<script>{"domain":"ghostcorp.com"}</script>', False),
    ("Booking.com", "booking.com", "<h1>booking.com is for sale</h1>", False),
    ("CrewAI", "crew.ai", "<title>CrewAI</title>", True),
    ("CrewAI", "crew.ai", "<h1><span class='x'>CrewAI</span></h1>", True),
    ("Character.AI", "character.ai", "<TITLE>Character.AI</TITLE>", True),
    ("Ghostcorp.com", "ghostcorp.com", "<title>Ghostcorp.com</title>", False),
    ("Ghostcorp.com", "ghostcorp.com", "<title>www.ghostcorp.com</title>", False),
    ("Ghostcorp.com", "ghostcorp.com", "<title>GHOSTCORP.COM</title>", False),
    ("Ghostcorp.com", "ghostcorp.com", "<title>WWW.Ghostcorp.COM</title>", False),
    ("Ghostcorp.com", "ghostcorp.com", "<title>https://ghostcorp.com/</title>", False),
    ("Ghostcorp.com", "ghostcorp.com", "<title>ghostcorp.com - Maintenance</title>", False),
    ("Ghostcorp.com", "ghostcorp.com", "<h1>ghostcorp.com is launching soon</h1>", False),
    ("Ghostcorp.com", "ghostcorp.com", "<h1>ghostcorp.com is registered at Namecheap</h1>", False),
    ("Crew AI", "crewai.com", "<title>CrewAI &amp; friends</title> crewai.com", True),
])
def test_a_page_must_name_the_competitor_itself(name, host, page, named):
    assert market_watch._names(page, name, host) is named


@pytest.mark.parametrize("piece", ["www.", "<title ", "<title>", "<meta ", "<meta og:site_name ",
                                   "domain ", "a.", "&amp;", "<span ", "<h1><span>"])
@pytest.mark.parametrize("name", ["Booking.com", "Booking"])
def test_a_hostile_page_cannot_keep_the_server_busy(name, piece):
    import time

    page = piece * (400_000 // len(piece))
    started = time.process_time()
    assert market_watch._names(page, name, "booking.com") is False
    assert time.process_time() - started < 3


async def test_an_old_shop_keyword_a_person_changed_stays(world):
    changed = {"id": "k-default-1", "keyword": "AI shopping", "tracked": False, "auto": False}
    world.company = world.company.model_copy(update={"intelligence_keywords": [changed]})
    await market_watch.refresh(world.company, suggest=True)
    assert world.company.intelligence_keywords[0] == changed


async def test_no_news_is_an_answer_and_an_article_is_used_once(world):
    world.answers["brief"] = {"points": [{"news": 1, "text": "One"}, {"news": 1, "text": "Again"}]}
    await market_watch.refresh(world.company, suggest=True)
    assert [p["text"] for p in (await market_watch.view("c1"))["points"]] == ["One"]
    world.reach.feeds = {}
    await market_watch.refresh(world.company, suggest=False)
    view = await market_watch.view("c1")
    assert view["points"] == [] and view["problem"] == ""


async def test_an_edit_while_the_model_thinks_is_kept(world, monkeypatch):
    mine = {"id": "c-1", "name": "Mine", "url": "mine.com", "auto": False, "tracked": ["pricing"]}
    shown = world.company

    def edited(_name, _host):
        world.company = world.company.model_copy(update={"intelligence_competitors": [mine]})
        return False

    monkeypatch.setattr(market_watch, "_answers", edited)
    await market_watch.refresh(shown, suggest=True)
    assert world.company.intelligence_competitors == [mine]


async def test_a_lookup_error_counts_as_a_try_and_a_deleted_company_leaves_nothing(world):
    world.answers["propose"] = KeyError("choices")
    await market_watch.refresh(world.company, suggest=True)
    view = await market_watch.view("c1")
    assert view["updated_at"] and "could not be renewed" in view["problem"]
    await market_watch.forget("c1")
    assert (await market_watch.view("c1"))["updated_at"] is None


@pytest.mark.parametrize("switch", ["kill", "web"])
async def test_nothing_runs_while_it_is_switched_off(world, monkeypatch, switch):
    from fastapi import HTTPException

    from packages.config import autonomy_limits

    if switch == "kill":
        monkeypatch.setattr(autonomy_limits, "kill_switch_engaged", lambda: True)
    else:
        monkeypatch.setattr(web_reach, "web_access_enabled", lambda: False)
    monkeypatch.setattr(market_watch, "_last_tick", -1e9)
    await market_watch.tick()
    with pytest.raises(HTTPException) as refused:
        await market_api.refresh_market(world.company)
    assert refused.value.status_code == 409 and not world.asked


async def test_the_briefing_is_kept_in_a_real_sqlite_file(world, monkeypatch, tmp_path):
    from packages.storage.sqlite import SQLiteStore

    database = SQLiteStore(str(tmp_path / "t.db"))
    monkeypatch.setattr(market_watch, "_collection", lambda: getattr(database, market_watch.COLLECTION))
    await market_watch.refresh(world.company, suggest=True)
    market_watch._memory.clear()
    assert len((await market_watch.view("c1"))["points"]) == 1
    await market_watch.forget("c1")
    assert (await market_watch.view("c1"))["points"] == []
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


def test_a_page_with_an_impossible_character_number_is_not_usable(world):
    world.reach.pages = {"rival.com": "<title>Rival</title>&#" + "9" * 5_000 + ";"}
    assert market_watch._answers("Rival", "rival.com") is None
