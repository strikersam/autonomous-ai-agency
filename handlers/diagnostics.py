"""handlers/diagnostics.py — Doctor: diagnostics with public/authenticated split.

Golden Path step #10: Doctor diagnostics with public/authenticated split
and real one-click fixes for common failure modes.

Public endpoints:
  GET  /api/diagnostics/status   — basic health (no auth required)
  GET  /api/diagnostics/health   — quick check: all services running?

Authenticated endpoints (require API key or admin session):
  GET  /api/diagnostics/deep     — full system scan (sessions, models, DB integrity)
  POST /api/diagnostics/fix      — attempt one-click fixes for diagnosed issues
  GET  /api/diagnostics/kpi      — autonomy KPIs snapshot
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import subprocess  # nosec B404 -- admin-controlled svc mgmt
import sys
import time
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("qwen-doctor")

MIN_FREE_DISK_GB = 1.0
MIN_AVAILABLE_RAM_GB = 0.5


# ── Diagnostic checks ─────────────────────────────────────────────────────


def _check_ollama(base_url: str) -> dict[str, Any]:
    """Check if Ollama is reachable and list loaded models.

    Sync helper — call from async handlers via ``asyncio.to_thread`` or use
    ``check_ollama_async`` to avoid blocking the event loop.
    """
    try:
        r = httpx.get(f"{base_url}/api/tags", timeout=5.0)
        models = [m["name"] for m in r.json().get("models", [])]
        return {"reachable": True, "model_count": len(models), "models": models}
    except Exception as exc:  # noqa: BLE001
        log.warning("Ollama health check failed for %s: %s", base_url, exc)
        return {"reachable": False, "error": "unreachable"}


async def check_ollama_async(base_url: str) -> dict[str, Any]:
    """Async Ollama reachability check — non-blocking for FastAPI handlers."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(f"{base_url}/api/tags")
        models = [m["name"] for m in r.json().get("models", [])]
        return {"reachable": True, "model_count": len(models), "models": models}
    except Exception as exc:
        return {"reachable": False, "error": f"{type(exc).__name__}: {exc}"}


def _check_sessions() -> dict[str, Any]:
    """Check agent session store health."""
    try:
        from agent.state import AgentSessionStore
        store = AgentSessionStore()
        db_path = Path(store._db_path)
        if db_path.exists():
            size_kb = db_path.stat().st_size / 1024
            return {
                "db_exists": True,
                "db_path": str(db_path),
                "db_size_kb": round(size_kb, 1),
            }
        return {"db_exists": False, "db_path": str(db_path)}
    except Exception as exc:
        return {"error": str(exc)}


def _check_workflow_engine() -> dict[str, Any]:
    """Check workflow engine health."""
    try:
        from workflow.engine import get_engine
        engine = get_engine()
        runs = engine.list_runs(limit=5)
        return {
            "engine_loaded": True,
            "total_runs": len(engine._runs),
            "recent_runs": [
                {"run_id": r.run_id, "status": r.status, "title": r.title}
                for r in runs
            ],
        }
    except Exception as exc:
        return {"engine_loaded": False, "error": str(exc)}


def _check_disk() -> dict[str, Any]:
    """Check disk space."""
    try:
        import shutil
        usage = shutil.disk_usage(Path.cwd())
        free_gb = usage.free / (1024 ** 3)
        total_gb = usage.total / (1024 ** 3)
        return {
            "total_gb": round(total_gb, 1),
            "free_gb": round(free_gb, 1),
            "healthy": free_gb >= MIN_FREE_DISK_GB,
        }
    except Exception as exc:
        return {"error": str(exc)}


def _check_event_log_integrity() -> dict[str, Any]:
    """Verify event log tables are not corrupted."""
    try:
        from agent.state import AgentSessionStore
        store = AgentSessionStore()
        with store._connect() as conn:
            sessions_count = conn.execute(
                "SELECT COUNT(*) FROM agent_sessions"
            ).fetchone()[0]
            events_count = conn.execute(
                "SELECT COUNT(*) FROM agent_events"
            ).fetchone()[0]
        return {
            "sessions_count": sessions_count,
            "events_count": events_count,
            "db_healthy": True,
        }
    except Exception as exc:
        return {"db_healthy": False, "error": str(exc)}


async def _check_provider_chain() -> dict[str, Any]:
    """Check LLM provider chain health."""
    try:
        from packages.ai.router import ProviderRouter, is_provider_on_cooldown
        # from_env reads saved provider state, so build it off the event loop.
        router = await asyncio.to_thread(ProviderRouter.from_env)
        providers = [
            {
                "id": p.provider_id,
                "type": p.type,
                "priority": p.priority,
                "on_cooldown": await is_provider_on_cooldown(p.provider_id),
            }
            for p in router.providers
        ]
        return {
            "provider_count": len(providers),
            "active_count": sum(1 for p in providers if not p["on_cooldown"]),
            "providers": providers,
        }
    except Exception:
        log.exception("Provider chain check failed")
        return {"error": "provider chain check failed"}


def _check_runtimes() -> dict[str, Any]:
    """Check all registered runtime health and circuit-breaker states."""
    try:
        from runtimes.manager import get_runtime_manager
        mgr = get_runtime_manager()
        health = mgr.health_summary()
        registered = mgr.list_runtimes()
        return {
            "runtime_count": len(registered),
            "healthy_count": sum(1 for h in health if h.get("available")),
            "runtimes": health,
        }
    except Exception as exc:
        return {"error": str(exc)}


def _check_workspaces() -> dict[str, Any]:
    """Check workspace directory structure and isolation using WorkspaceManager."""
    try:
        from workspace.manager import WorkspaceManager
        mgr = WorkspaceManager()
        diag = mgr.diagnostics()
        return {
            "root": diag["base_root"],
            "root_exists": diag["base_root_exists"],
            "workspace_count": diag["workspaces"]["total"],
            "by_status": diag["workspaces"]["by_status"],
            "metrics": diag["metrics"],
        }
    except Exception as exc:
        return {"error": str(exc)}


def _check_github_readiness() -> dict[str, Any]:
    """Check GitHub token validity, scopes, and repo access."""
    try:
        import shutil
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or os.environ.get("GH_PAT")
        checks: dict[str, Any] = {"git_binary": bool(shutil.which("git")), "token_found": bool(token)}
        if not token:
            return {**checks, "status": "no_token"}
        headers = {"Authorization": f"token {token}", "Accept": "application/vnd.github+json"}
        r = httpx.get("https://api.github.com/user", headers=headers, timeout=5.0)
        if r.status_code == 200:
            user = r.json()
            scopes = r.headers.get("X-OAuth-Scopes", "").split(", ")
            checks["user"] = user.get("login")
            checks["has_repo_scope"] = "repo" in scopes
            checks["scopes"] = scopes
            checks["status"] = "ok"
        else:
            checks["status"] = f"http_{r.status_code}"
        return checks
    except Exception as exc:
        return {"error": str(exc)}


async def _check_company_graph() -> dict[str, Any]:
    """Check company graph integrity: DB connectivity and index health."""
    try:
        from services.company_graph_store import get_company_graph_store
        store = get_company_graph_store()
        return {
            "store_connected": True,
            "companies_count": await store.count_companies(),
            "store_backend": store.backend,
        }
    except Exception:
        log.exception("Company graph check failed")
        return {"store_connected": False, "error": "company graph store unreachable"}


def _check_feature_matrix() -> dict[str, Any]:
    """Check feature matrix maturity levels and availability."""
    try:
        from features.matrix import get_feature_matrix
        matrix = get_feature_matrix()
        entries = matrix._entries
        by_maturity: dict[str, list[str]] = {}
        for e in entries.values():
            mat = e.maturity.value
            if mat not in by_maturity:
                by_maturity[mat] = []
            by_maturity[mat].append(e.feature_id)
        return {
            "total_features": len(entries),
            "by_maturity": by_maturity,
            "disabled_count": sum(1 for e in entries.values() if not e.enabled),
        }
    except Exception as exc:
        return {"error": str(exc)}


def _check_ci_parity() -> dict[str, Any]:
    """Check that CI workflows exist and are syntactically valid."""
    try:
        wf_dir = Path(".github/workflows")
        if not wf_dir.exists():
            return {"workflows_found": 0, "error": ".github/workflows not found"}
        workflows = list(wf_dir.glob("*.yml")) + list(wf_dir.glob("*.yaml"))
        results = []
        for wf in workflows:
            try:
                import yaml
                with open(wf) as f:
                    yaml.safe_load(f)
                results.append({"name": wf.name, "valid": True})
            except Exception as e:
                results.append({"name": wf.name, "valid": False, "error": str(e)})
        return {"workflows_found": len(workflows), "workflows": results}
    except Exception as exc:
        return {"error": str(exc)}


def _lint_skill_file(skill_md: Path) -> str | None:
    """Return a generic reason a SKILL.md is broken, or None if it parses."""
    try:
        text = skill_md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return "unreadable"
    if not text.strip():
        return "empty file"
    if not text.startswith("---"):
        return "missing frontmatter"
    # Delimiters are whole lines; a '---' inside a quoted value must not split.
    import re
    fm = re.match(r"---[ \t]*\r?\n(.*?)^---[ \t]*$", text, re.DOTALL | re.MULTILINE)
    if fm is None:
        return "unterminated frontmatter"
    try:
        import yaml
        meta = yaml.safe_load(fm.group(1))
    except Exception:  # noqa: BLE001 -- detail deliberately not surfaced (rule 27)
        return "invalid frontmatter yaml"
    if not isinstance(meta, dict):
        return "frontmatter is not a mapping"
    for key in ("name", "description"):
        if not meta.get(key):
            return f"frontmatter missing '{key}'"
    return None


def _check_skill_files(skills_dir: str = ".claude/skills") -> dict[str, Any]:
    """Report SKILL.md files that are broken (path + generic reason only)."""
    import glob

    root = Path(skills_dir)
    if not root.exists():
        return {"skills_found": 0, "broken": []}
    files = sorted(Path(p) for p in glob.glob(str(root / "**" / "SKILL.md"), recursive=True))
    broken = []
    for f in files:
        reason = _lint_skill_file(f)
        if reason:
            broken.append({"path": f.as_posix(), "reason": reason})
    return {"skills_found": len(files), "broken": broken}


def _check_background_liveness() -> dict[str, Any]:
    """Check background agent is alive and processing tasks via proxy module."""
    try:
        from proxy import BACKGROUND_AGENT
        alive = BACKGROUND_AGENT.is_alive() if hasattr(BACKGROUND_AGENT, "is_alive") else bool(BACKGROUND_AGENT._thread and BACKGROUND_AGENT._thread.is_alive())
        return {
            "background_alive": alive,
            "queue_size": BACKGROUND_AGENT._queue.qsize() if hasattr(BACKGROUND_AGENT, "_queue") else -1,
        }
    except Exception as exc:
        return {"error": str(exc)}


# ── Fixes ─────────────────────────────────────────────────────────────────


def _fix_restart_ollama() -> dict[str, Any]:
    """Attempt to restart Ollama."""
    try:
        if sys.platform == "win32":
            result = subprocess.run(
                ["powershell", "-Command", "Restart-Service", "Ollama", "-ErrorAction", "SilentlyContinue"],
                capture_output=True, text=True, timeout=15,
            )
        else:
            result = subprocess.run(
                ["systemctl", "restart", "ollama"],
                capture_output=True, text=True, timeout=15,
            )
        if result.returncode != 0:
            return {"action": "restart_ollama", "success": False, "error": result.stderr.strip()}
        return {"action": "restart_ollama", "success": True}
    except Exception as exc:
        return {"action": "restart_ollama", "success": False, "error": str(exc)}


async def _fix_clear_cooldowns() -> dict[str, Any]:
    """Clear provider cooldowns to allow retry."""
    try:
        from packages.ai.router import clear_cooldowns
        await clear_cooldowns()
        return {"action": "clear_cooldowns", "success": True}
    except Exception:
        log.exception("Clearing provider cooldowns failed")
        return {"action": "clear_cooldowns", "success": False, "error": "could not clear provider cooldowns"}


def _fix_restart_background() -> dict[str, Any]:
    """Restart the background agent worker thread."""
    try:
        from proxy import BACKGROUND_AGENT
        if BACKGROUND_AGENT is None:
            return {"action": "restart_background", "success": False, "error": "Background agent singleton not available"}
        BACKGROUND_AGENT.stop()
        BACKGROUND_AGENT.start()
        return {"action": "restart_background", "success": True}
    except Exception as exc:
        return {"action": "restart_background", "success": False, "error": str(exc)}


AVAILABLE_FIXES: dict[str, Any] = {
    "restart_ollama": _fix_restart_ollama,
    "clear_cooldowns": _fix_clear_cooldowns,
    "restart_background": _fix_restart_background,
}


# ── Public API ────────────────────────────────────────────────────────────


def run_public_status(*, start_time: float | None = None) -> dict[str, Any]:
    """Public status: basic health without exposing internals."""
    ollama = _check_ollama(os.environ.get("OLLAMA_BASE", "http://localhost:11434"))
    result: dict[str, Any] = {
        "status": "healthy" if ollama.get("reachable") else "degraded",
        "ollama": ollama,
    }
    if start_time is not None:
        result["uptime"] = f"{time.time() - start_time:.0f}s"
    return result


async def run_deep_diagnostics() -> dict[str, Any]:
    """Full system scan — requires authentication.

    Covers the 8 Doctor check categories from issue #467 Section F, plus skill files:
    - providers: LLM provider chain health
    - runtimes: registered runtime health and circuit-breaker states
    - workspaces: workspace directory structure and isolation
    - GitHub readiness: token validity, scopes, repo access
    - company graph integrity: DB connectivity and index health
    - feature matrix sanity: maturity levels and availability
    - CI parity: workflow files are syntactically valid
    - background liveness: background agent worker is alive
    - skill files: SKILL.md files that fail to parse (path + generic reason)
    """
    base = os.environ.get("OLLAMA_BASE", "http://localhost:11434")
    results = await asyncio.gather(
        asyncio.to_thread(_check_ollama, base),
        asyncio.to_thread(_check_sessions),
        asyncio.to_thread(_check_workflow_engine),
        asyncio.to_thread(_check_disk),
        asyncio.to_thread(_check_event_log_integrity),
        _check_provider_chain(),
        asyncio.to_thread(_check_runtimes),
        asyncio.to_thread(_check_workspaces),
        asyncio.to_thread(_check_github_readiness),
        _check_company_graph(),
        asyncio.to_thread(_check_feature_matrix),
        asyncio.to_thread(_check_ci_parity),
        asyncio.to_thread(_check_background_liveness),
        asyncio.to_thread(_check_skill_files),
    )

    return {
        "ollama": results[0],
        "sessions": results[1],
        "workflow": results[2],
        "disk": results[3],
        "event_log": results[4],
        "provider_chain": results[5],
        "runtimes": results[6],
        "workspaces": results[7],
        "github": results[8],
        "company_graph": results[9],
        "feature_matrix": results[10],
        "ci_parity": results[11],
        "background_liveness": results[12],
        "skill_files": results[13],
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


async def run_fix(fix_name: str) -> dict[str, Any]:
    """Attempt a named one-click fix."""
    fix_fn = AVAILABLE_FIXES.get(fix_name)
    if fix_fn is None:
        return {"error": f"Unknown fix '{fix_name}'. Available: {sorted(AVAILABLE_FIXES.keys())}"}
    result = fix_fn()
    return await result if inspect.isawaitable(result) else result


def list_available_fixes() -> list[dict[str, Any]]:
    """Return all available one-click fixes."""
    return [
        {
            "name": "restart_ollama",
            "description": "Restart the Ollama service (Windows Service Manager or systemctl)",
            "requires_auth": True,
        },
        {
            "name": "clear_cooldowns",
            "description": "Clear all provider cooldowns to allow immediate retry",
            "requires_auth": True,
        },
        {
            "name": "restart_background",
            "description": "Restart the background agent worker thread",
            "requires_auth": True,
        },
    ]
