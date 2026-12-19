"""``POST /api/workflow/orchestrator/runs/{run_id}/resume``: resume a failed or cancelled run.

The run continues from its first phase without output; finished phases are not
re-run. A run whose plan was never approved goes back to the approval gate, and
the kill switch and per-user quota apply as for any execution (both are checked
in ``WorkflowOrchestrator.execute``). Owner or admin only, like ``approve``.
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

log = logging.getLogger("qwen-proxy")


def build_workflow_resume_router(
    require_user: Callable[..., Awaitable[dict]],
    owned_run_or_404: Callable[[Any, str, dict], Any],
    get_orchestrator: Callable[[], Any],
) -> APIRouter:
    """The resume route, using the server's own auth and ownership helpers."""
    router = APIRouter(prefix="/api/workflow/orchestrator", tags=["workflow-orchestrator"])

    @router.post("/runs/{run_id}/resume")
    async def resume_workflow_run(run_id: str, user: dict = Depends(require_user)) -> JSONResponse:
        """Resume a failed or cancelled run from its first unfinished phase."""
        orchestrator = get_orchestrator()
        owned_run_or_404(orchestrator, run_id, user)  # 404, not 403: run ids aren't enumerable
        try:
            run = await orchestrator.resume_failed(run_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="Run not found")
        except ValueError as exc:
            log.info("Workflow run %s not resumed: %s", run_id, exc)
            raise HTTPException(status_code=409, detail="Run cannot be resumed")
        except Exception:
            log.exception("Resuming workflow run %s failed", run_id)
            raise HTTPException(status_code=500, detail="Resume failed")
        status_code = 202 if run.status == "queued" else 200
        return JSONResponse({"status": run.status, "run": run.as_dict()}, status_code=status_code)

    return router
