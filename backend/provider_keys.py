"""Which brain providers have an API key set, and whether paid ones may serve.

``GET /api/brain/provider-keys`` lets the Providers screen tell "no key" apart
from "key set, but paid access is off". The routing layer hides paid providers
while paid access is off, so before this a provider whose key was set on the
backend still read "Not set up". Booleans only: no key, key name or base URL.
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

log = logging.getLogger("qwen-proxy")


class ProviderKeyState(BaseModel):
    """One brain provider's key and chain membership."""

    id: str
    tier: str
    key_present: bool
    in_chain: bool


class ProviderKeysReport(BaseModel):
    """Key presence for every brain provider in the failover registry."""

    paid_allowed: bool
    providers: list[ProviderKeyState] = []


def build_report(
    specs: list[dict[str, Any]],
    chain_ids: set[str],
    key_present: Callable[[dict[str, Any]], bool],
    paid_allowed: bool,
) -> ProviderKeysReport:
    """Fold the registry, the live chain and key presence into one report."""
    return ProviderKeysReport(
        paid_allowed=paid_allowed,
        providers=[
            ProviderKeyState(
                id=str(s["id"]), tier=str(s.get("tier") or ""),
                key_present=key_present(s) or str(s["id"]) in chain_ids,
                in_chain=str(s["id"]) in chain_ids,
            )
            for s in specs
        ],
    )


def spec_key_present(spec: dict[str, Any]) -> bool:
    """True when the provider's key is set, via the brain config or its registry env var."""
    from packages.ai.brain_config import env_key_present, provider_key_present

    pid = str(spec["id"])
    if pid == "cloudflare":
        return provider_key_present(pid)  # needs the account id as well as the token
    return provider_key_present(pid) or env_key_present(spec.get("key_env"))


def _default_report() -> ProviderKeysReport:
    from services.brain_failover import (
        _PROVIDER_REGISTRY,
        get_failover_manager,
        paid_providers_allowed,
    )

    chain = {str(p.id) for p in get_failover_manager().get_providers()}
    return build_report(list(_PROVIDER_REGISTRY), chain, spec_key_present, paid_providers_allowed())


def build_provider_keys_router(
    require_user: Callable[..., Awaitable[dict]],
    source: Callable[[], ProviderKeysReport] = _default_report,
) -> APIRouter:
    """Return the authenticated ``/api/brain/provider-keys`` router."""
    api = APIRouter()

    @api.get("/api/brain/provider-keys", response_model=ProviderKeysReport)
    async def provider_keys(_user: dict = Depends(require_user)) -> ProviderKeysReport:
        """Which brain providers have a key set, and whether paid ones may serve."""
        try:
            from fastapi.concurrency import run_in_threadpool

            # The paid policy can read Mongo/SQLite: keep it off the event loop.
            return await run_in_threadpool(source)
        except Exception:
            log.exception("Provider key report failed")
            raise HTTPException(status_code=500, detail="Provider key check failed")

    return api
