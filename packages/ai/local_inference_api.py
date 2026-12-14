"""packages/ai/local_inference_api.py — admin endpoints for local inference status.

* ``GET  /api/providers/local-status``  hardware, every local endpoint (classified
  failures, installed and loaded models, capabilities) and per role recommendations
* ``POST /api/providers/local-warm``    load one installed model on a local Ollama
  endpoint, only if it fits in free memory; nothing is ever downloaded
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from packages.ai import local_inference

log = logging.getLogger("qwen-proxy")


class WarmRequest(BaseModel):
    provider_id: str = Field(max_length=100)
    model: str = Field(min_length=1, max_length=200)


class WarmResult(BaseModel):
    model: str
    loaded: bool
    already: bool


def build_local_inference_router(get_current_user: Callable[..., Any]) -> APIRouter:
    """The router; every route needs an admin."""

    async def admin(user: Any = Depends(get_current_user)) -> Any:
        from backend.company_api import _is_admin

        if not _is_admin(user):
            raise HTTPException(status_code=403, detail="Admin access required")
        return user

    router = APIRouter(prefix="/api/providers", tags=["providers"], dependencies=[Depends(admin)])

    @router.get("/local-status", response_model=local_inference.LocalStatus)
    async def local_status() -> local_inference.LocalStatus:
        return await local_inference.status()

    @router.post("/local-warm", response_model=WarmResult)
    async def local_warm(body: WarmRequest) -> WarmResult:
        provider = next((p for p in local_inference.local_providers()
                         if p.id == body.provider_id), None)
        if provider is None:
            raise HTTPException(status_code=404, detail="Local provider not found")
        try:
            return WarmResult(**await local_inference.warm_up(provider, body.model))
        except local_inference.WarmUpRefused as exc:
            log.info("local warm-up of %s refused: %s", body.model, exc)
            raise HTTPException(status_code=409, detail="Warm-up refused; see local status") from exc

    return router
