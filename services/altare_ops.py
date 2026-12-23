"""services/altare_ops.py — watch the agency's own Altare deploys and heal failures.

When a build fails, Altare keeps the previous version running. So the agency is
alive, healthy, and quietly not running the code on master; its own logs hold
nothing about it. This loop asks Altare and hands what it finds to the same intake
the Render monitor uses (ImprovementLoop plus a verified heal in SelfHealingAgent).

Signals: ``deploy_failed`` and ``deploy_stalled``. Errors the running app logs are
left to ``agent/log_monitor.py``, which already heals them; reading them back from
Altare would file each one twice. Altare's MCP server has no metrics tool for apps,
so there is no memory check.

Read-only: it never deploys, restarts or edits a variable.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from agent.mcp_client import MCPUnavailableError
from packages.config import settings
from packages.integrations.altare_mcp import get_altare_mcp
from services.render_ops import (
    STALLED_DEPLOY_SECONDS, RenderFinding, RenderOpsMonitor, _rfc3339, _utcnow,
)

log = logging.getLogger("qwen-proxy")

_IN_PROGRESS = frozenset({"waiting", "deploying"})


class AltareOpsMonitor(RenderOpsMonitor):
    """The Render monitor's filing, cooldown and healing, fed by Altare's deploys."""

    def __init__(self, client: Any = None) -> None:
        super().__init__(client=client or get_altare_mcp())
        # Altare's deploy list carries no timestamps, so a stall is measured from
        # the first tick that saw the deploy in progress: app -> (deploy id, when).
        self._in_progress_since: dict[str, tuple[str, float]] = {}

    def get_status(self) -> dict[str, Any]:
        """The Render status shape, with Altare's switches. Never writes."""
        return {
            **super().get_status(),
            "enabled": settings.is_altare_ops_enabled,
            "write_allowed": False,
            "interval_seconds": settings.altare_ops_interval_seconds,
        }

    async def scan(self) -> list[RenderFinding]:
        """Check every watched app's newest deploy. Never raises."""
        self._ticks += 1
        self._last_tick_at = _rfc3339(_utcnow())
        findings: list[RenderFinding] = []
        errors: list[str] = []
        try:
            apps = await self._client.watched_apps()
        except (MCPUnavailableError, RuntimeError) as exc:
            self._last_error = f"app discovery failed: {exc}"
            log.warning("AltareOps: %s", self._last_error)
            return []
        for app, name in apps.items():
            try:
                deploys = await self._client.deploys(app)
            except (MCPUnavailableError, RuntimeError) as exc:
                errors.append(f"deploy check failed for {name}: {exc}")
                continue
            if deploys:
                findings.extend(self._check(app, name, deploys[0]))
        self._last_error = "; ".join(errors)
        if errors:
            log.warning("AltareOps: %s", self._last_error)
        return findings

    def _check(self, app: str, name: str, deploy: dict[str, Any]) -> list[RenderFinding]:
        """Flag a newest deploy that failed, or that has been building too long."""
        deploy_id, status = str(deploy.get("id", "")), deploy.get("status")
        if status not in _IN_PROGRESS:
            self._in_progress_since.pop(app, None)
        what = f"`{deploy.get('short', '')}` ({deploy.get('message', '')})"
        if status == "failed":
            return [_finding(
                "deploy_failed", "critical", app, name, deploy,
                f"Altare deploy failed for {name} ({deploy.get('short', '')})",
                f"The newest deploy of `{name}`, {what}, failed: "
                f"{deploy.get('error') or 'no reason given'}. Altare keeps the previous "
                "version running, so the live code is not the code on master.",
            )]
        if status in _IN_PROGRESS:
            seen_id, since = self._in_progress_since.get(app, ("", 0.0))
            if seen_id != deploy_id:
                since = time.monotonic()
                self._in_progress_since[app] = (deploy_id, since)
            waited = time.monotonic() - since
            if waited > STALLED_DEPLOY_SECONDS:
                return [_finding(
                    "deploy_stalled", "high", app, name, deploy,
                    f"Altare deploy stalled for {name} ({deploy.get('short', '')})",
                    f"The deploy of {what} has been `{status}` for at least "
                    f"{int(waited // 60)} minutes.",
                )]
        return []


def _finding(
    kind: str, severity: str, app: str, name: str, deploy: dict[str, Any], title: str, detail: str,
) -> RenderFinding:
    return RenderFinding(
        kind=kind, service_id=app, service_name=name, severity=severity, title=title,
        detail=detail, platform="Altare",
        evidence={"deploy_id": deploy.get("id"), "status": deploy.get("status"),
                  "commit": deploy.get("sha"), "error": deploy.get("error")},
    )


_monitor: AltareOpsMonitor | None = None


def get_altare_ops_monitor() -> AltareOpsMonitor:
    """Return the shared monitor."""
    global _monitor
    if _monitor is None:
        _monitor = AltareOpsMonitor()
    return _monitor


async def altare_ops_loop() -> None:
    """Tick forever. The switch and interval are read every round, so both are live."""
    log.info("Altare ops loop started")
    while True:
        await asyncio.sleep(max(60, settings.altare_ops_interval_seconds))
        if not settings.is_altare_ops_enabled:
            continue
        try:
            await get_altare_ops_monitor().tick()
        except Exception as exc:  # noqa: BLE001 - the loop must outlive its errors
            log.warning("Altare ops tick failed: %s", exc)
