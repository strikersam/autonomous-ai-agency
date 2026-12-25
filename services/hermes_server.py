"""services/hermes_server.py — the agency's OWN Hermes runtime server.

This is *our* Hermes server, not an external NousResearch deployment. It speaks
the exact HTTP API that ``runtimes/adapters/hermes.py`` already calls
(``GET /health`` + ``POST /tasks``) and executes every task through our own
``InternalAgentAdapter`` — i.e. on the agency's configured brain (Cerebras /
Groq / NIM / Ollama). So "turning Hermes on" needs no third-party service: run
this app (locally, in docker-compose, or as a sidecar), point ``HERMES_BASE_URL``
at it, and the Hermes runtime lights up.

Run it:
    uvicorn services.hermes_server:app --host 0.0.0.0 --port 8100

Then set ``HERMES_BASE_URL=http://<host>:8100`` on the backend and the Doctor /
Runtimes page will report Hermes as available.

Design notes
------------
* Synchronous execution: ``/tasks`` runs the task to completion and returns the
  result inline (``status="done"``). The adapter also supports an async
  ``queued``/``running`` + poll flow, but we keep it simple and synchronous —
  the adapter handles either shape.
* The response keys (``success`` / ``output`` / ``artifacts`` / ``status``) are
  exactly the ones ``HermesAdapter.execute`` reads back, so no translation layer
  is needed on the client side.
* Never logs secrets. The optional bearer check uses ``HERMES_API_KEY`` only to
  gate access when the operator sets one.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import math
import os
import time
import uuid
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

log = logging.getLogger("hermes-server")

app = FastAPI(title="Agency Hermes", version="1.0.0")


class TaskIn(BaseModel):
    """Body for POST /tasks — mirrors the payload HermesAdapter.execute sends."""

    task_id: str | None = None
    instruction: str
    task_type: str = "code_review"
    timeout_sec: int = 600
    context: dict[str, Any] | None = None
    workspace_path: str | None = None
    model: str | None = None
    tool_allowlist: list[str] | None = None
    # The adapter may also send a kimi_bridge config for browser tasks; accept
    # and ignore it here (InternalAgentAdapter resolves its own provider).
    kimi_bridge: dict[str, Any] | None = None


def _check_auth(authorization: str | None) -> None:
    """Bearer gate for task execution. Fails closed when HERMES_API_KEY is unset.

    ``/tasks`` runs the agent loop with caller-supplied context (workspace,
    tokens) on a publicly reachable service, so it is never open by default.
    """
    expected = (os.environ.get("HERMES_API_KEY") or "").strip()
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not expected or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="Invalid Hermes API key")


@app.get("/health")
async def health() -> dict[str, Any]:
    """Liveness probe the HermesAdapter.health_check() calls.

    Returns 200 + JSON. ``version`` is surfaced by the adapter into RuntimeHealth.
    """
    return {
        "status": "ok",
        "runtime": "hermes",
        "ours": True,          # this is the agency's own Hermes, not NousResearch
        "version": app.version,
    }


def _resolve_model_preference(requested: str | None) -> str | None:
    """Pick the model for a Hermes run: the caller's choice, else the coder.

    This is what makes routing a task to Hermes different from internal_agent.
    Hermes executes *through* ``InternalAgentAdapter``, so on the same model it
    is byte-for-byte what the fallback would have done plus an HTTP hop, and
    ``RUNTIME_CODE_GENERATION=hermes`` would buy nothing. Preferring the
    coding specialist is the difference.

    ``resolve_coding_model_preference`` is reused rather than reimplemented (one
    source of truth), and returns ``None`` unless the coding brain is enabled and
    the active provider can serve it — so a deployment that has not opted in is
    unchanged. A resolver failure is never fatal: a model preference is an
    optimisation, not a precondition for running the task.
    """
    if requested:
        return requested
    try:
        from packages.ai.brain_config import resolve_coding_model_preference
        return resolve_coding_model_preference()
    except Exception as exc:  # noqa: BLE001 — never fail a task over a preference
        log.debug("hermes_server: coding-model preference unavailable: %s", exc)
        return None


# What the caller needs from the run besides its text. Never the whole metadata:
# it carries the request context, which holds the GitHub token.
_RETURNED_METADATA = (
    "raw_result", "changed_files", "agent_comment", "task_status", "review_reason", "interrupted",
    "edit_comments",
)


def _returned_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """The run's verdict, steps and report, so the task can be verified and settled.

    Dropping these left every Hermes task without a verdict or a failure report.
    """
    return {k: _json_safe(metadata[k]) for k in _RETURNED_METADATA if metadata and metadata.get(k) is not None}


def _json_safe(value: Any, depth: int = 0) -> Any:
    """*value* as plain JSON. A reply that cannot be encoded reads as a crash, and the
    finished task would be run a second time."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace").decode("utf-8")
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if depth > 20:
        return "[truncated]"
    if isinstance(value, dict):
        return {_json_safe(str(k)): _json_safe(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(v, depth + 1) for v in value]
    if isinstance(value, BaseModel):
        return _json_safe(value.model_dump(), depth + 1)
    return _json_safe(str(value))


def _one_line(text: str) -> str:
    """Escape control characters and backslashes; keep printable Unicode (``café``)."""
    return "".join(
        ch if ch.isprintable() and ch != "\\" else ch.encode("unicode_escape").decode("ascii")
        for ch in text
    )


def _log_task_failure(task_id: str, exc: BaseException) -> None:
    """Log a failed task with its reason on the first line.

    The activity feed and alerts show only the first line, so without the reason
    every failure read as a bare "task X failed". Line breaks in the id or the
    message are escaped so neither can push the reason off that line.
    """
    log.exception("hermes_server: task %s failed: %s: %s",
                  _one_line(str(task_id)), type(exc).__name__, _one_line(str(exc)[:200]))


@app.post("/tasks")
async def run_task(
    body: TaskIn,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Execute a task synchronously via the InternalAgentAdapter (our brain).

    Response keys match what ``HermesAdapter.execute`` reads back.
    """
    _check_auth(authorization)

    # Local imports: the adapter/agent stack is heavy, so resolve per-request.
    from runtimes.adapters.internal_agent import InternalAgentAdapter
    from runtimes.base import TaskSpec

    task_id = body.task_id or str(uuid.uuid4())
    spec = TaskSpec(
        task_id=task_id,
        instruction=body.instruction,
        task_type=body.task_type or "code_review",
        workspace_path=body.workspace_path,
        model_preference=_resolve_model_preference(body.model),
        timeout_sec=int(body.timeout_sec or 600),
        context=body.context or {},
        tool_allowlist=body.tool_allowlist,
    )

    t0 = time.monotonic()
    # This Hermes server IS a sanctioned autonomous execution endpoint — it exists
    # solely to run the internal agent for the HermesAdapter. It reaches the
    # adapter over an HTTP hop (the adapter POSTs to this in-process server on
    # :8100), and a ContextVar does not cross that boundary: the orchestrator
    # ``_BYPASS`` set by the calling coordinator lives in the caller's context,
    # not in this request handler's. Without re-establishing it here, every task
    # routed through the Hermes runtime hits AgentRunner.run()'s orchestrator-mode
    # block and fails 100% of the time. Set it locally around the execute() call,
    # exactly as the other sanctioned callers (tasks/service.py, ceo_dispatcher,
    # direct_chat) do, and always reset it in ``finally`` so it never leaks.
    from services import workflow_orchestrator as _wo
    _bypass_token = _wo._BYPASS.set(True)
    try:
        # A caller that gave up does not stop this handler, so the run ends itself:
        # otherwise it kept using the brain beside the attempt that replaced it.
        result = await asyncio.wait_for(InternalAgentAdapter().execute(spec), timeout=spec.timeout_sec)
    except Exception as exc:  # noqa: BLE001 — surface as a failed task, never 500-crash
        _log_task_failure(task_id, exc)
        return {
            "task_id": task_id,
            "status": "failed",
            "success": False,
            # The run crashed rather than finished: the caller tries another agent.
            "crashed": True,
            "output": f"Hermes task failed: {str(exc) or type(exc).__name__}",
            "artifacts": [],
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
    finally:
        _wo._BYPASS.reset(_bypass_token)

    return {
        "task_id": task_id,
        "status": "done" if result.success else "failed",
        "success": bool(result.success),
        "output": _json_safe(result.output or ""),
        "artifacts": list(getattr(result, "artifacts", []) or []),
        "model_used": getattr(result, "model_used", None),
        "metadata": _returned_metadata(getattr(result, "metadata", None)),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }
