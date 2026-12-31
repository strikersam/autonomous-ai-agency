"""``/api/company/{company_id}/market``: the news briefing of the "Your market" screen."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend.company_api import get_company_access
from services import market_watch

router = APIRouter(prefix="/api/company", tags=["market"])


class MarketPoint(BaseModel):
    text: str
    action: str = ""
    title: str
    url: str


class MarketArticle(BaseModel):
    title: str
    url: str
    about: str = ""


class MarketView(BaseModel):
    points: list[MarketPoint]
    news: list[MarketArticle]
    updated_at: float | None = None
    suggested_at: float | None = None
    problem: str = ""
    running: bool = False


@router.get("/{company_id}/market", response_model=MarketView)
async def get_market(company: Any = Depends(get_company_access)) -> dict[str, Any]:
    """The latest briefing with its articles."""
    return await market_watch.view(company.id)


@router.post("/{company_id}/market/refresh", response_model=MarketView, status_code=202)
async def refresh_market(company: Any = Depends(get_company_access)) -> dict[str, Any]:
    """Renew competitors, keywords, news and briefing in the background."""
    from agent.web_reach import web_access_enabled

    if not web_access_enabled():
        raise HTTPException(status_code=409, detail="Web access is switched off in the platform controls")
    if await market_watch.start(company) == "too_soon":
        raise HTTPException(status_code=429, detail="It was renewed a moment ago. Try again in five minutes")
    return await market_watch.view(company.id)
