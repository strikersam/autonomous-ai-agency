"""backend/altare_router.py — the agency's view of its own Altare deploys.

Admin-only and read-only, like ``backend/render_router.py``:

  GET /api/altare/health      → MCP reachability + tool count
  GET /api/altare/ops/status  → ops-loop counters
  GET /api/altare/ops/scan    → run one scan now, report findings, file nothing
"""
from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend.render_router import RenderOpsStatus


class AltareHealth(BaseModel):
    """Response of ``GET /api/altare/health``."""

    configured: bool
    reachable: bool
    tool_count: int = 0
    reason: str = ""


class AltareFinding(BaseModel):
    """One platform problem."""

    kind: str
    service_id: str
    service_name: str
    severity: str
    title: str
    detail: str
    signature: str


class AltareScan(BaseModel):
    """Response of ``GET /api/altare/ops/scan``."""

    findings: list[AltareFinding]
    count: int
    status: RenderOpsStatus


def build_altare_router(get_current_user: Callable[..., Any]) -> APIRouter:
    """Build the ``/api/altare`` routes."""
    router = APIRouter(prefix="/api/altare", tags=["altare"])

    async def require_admin(user: dict = Depends(get_current_user)) -> None:
        if str((user or {}).get("role") or "").strip().lower() != "admin":
            raise HTTPException(status_code=403, detail="Admin-only endpoint")

    @router.get("/health", dependencies=[Depends(require_admin)])
    async def altare_health() -> AltareHealth:
        """Whether the agency can reach Altare over MCP right now."""
        from packages.integrations.altare_mcp import get_altare_mcp
        return AltareHealth.model_validate(await get_altare_mcp().health())

    @router.get("/ops/status", dependencies=[Depends(require_admin)])
    async def altare_ops_status() -> RenderOpsStatus:
        """Counters of the monitoring loop."""
        from services.altare_ops import get_altare_ops_monitor
        return RenderOpsStatus.model_validate(get_altare_ops_monitor().get_status())

    @router.get("/ops/scan", dependencies=[Depends(require_admin)])
    async def altare_ops_scan() -> AltareScan:
        """What Altare thinks is wrong right now. Files nothing."""
        from services.altare_ops import get_altare_ops_monitor
        monitor = get_altare_ops_monitor()
        findings = [f.as_dict() for f in await monitor.scan()]
        return AltareScan.model_validate(
            {"findings": findings, "count": len(findings), "status": monitor.get_status()}
        )

    return router
