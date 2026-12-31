"""Optional Langfuse traces for chat requests (commercial-equivalent metadata)."""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

import httpx
try:
    from pymongo import MongoClient
except ImportError:
    MongoClient = None

from commercial_equivalent import estimate_commercial_equivalent_usd

log = logging.getLogger("qwen-proxy")

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


def _env_val(name: str) -> str:
    """Read env; strip whitespace and a single pair of surrounding quotes (common copy-paste)."""
    raw = os.environ.get(name, "") or ""
    v = raw.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
        v = v[1:-1].strip()
    return v


def _langfuse_enabled() -> bool:
    return bool(_env_val("LANGFUSE_PUBLIC_KEY") and _env_val("LANGFUSE_SECRET_KEY"))


def _base_url() -> str:
    host = _env_val("LANGFUSE_BASE_URL") or _env_val("LANGFUSE_HOST")
    if not host:
        host = "https://cloud.langfuse.com"
    return host.rstrip("/")


def _truncate_for_langfuse(obj: Any, max_chars: int = 48_000) -> Any:
    """Avoid oversized payloads that make Langfuse reject the event."""
    if obj is None:
        return None
    if isinstance(obj, str):
        if len(obj) <= max_chars:
            return obj
        return obj[: max_chars - 20] + "\n…[truncated]"
    try:
        s = json.dumps(obj, default=str)
    except TypeError:
        s = str(obj)
    if len(s) <= max_chars:
        return json.loads(s) if s.startswith(("{", "[")) else s
    return s[: max_chars - 20] + "\n…[truncated]"


def _otlp_exporter(pk: str, sk: str, host: str) -> Any:
    """The SDK's own OTLP exporter setup, wrapped so every batch result is counted."""
    import base64

    from langfuse import __version__ as sdk_version
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    auth = base64.b64encode(f"{pk}:{sk}".encode()).decode("ascii")
    inner = OTLPSpanExporter(
        endpoint=f"{host.rstrip('/')}/api/public/otel/v1/traces",
        headers={
            "Authorization": f"Basic {auth}",
            "x-langfuse-sdk-name": "python",
            "x-langfuse-sdk-version": sdk_version,
            "x-langfuse-public-key": pk,
            # Without v4 Langfuse Cloud delays new spans by up to 15 minutes.
            "x-langfuse-ingestion-version": "4",
        },
    )
    return _RecordingExporter(inner)


def get_langfuse_client():  # type: ignore[no-untyped-def]
    if not _langfuse_enabled():
        return None
    try:
        from langfuse import Langfuse
    except ImportError:
        log.warning("Langfuse env vars set but langfuse package not installed")
        return None
    host = _base_url()
    pk, sk = _env_val("LANGFUSE_PUBLIC_KEY"), _env_val("LANGFUSE_SECRET_KEY")
    kwargs: dict[str, Any] = {"public_key": pk, "secret_key": sk, "host": host}
    try:
        fa = int(_env_val("LANGFUSE_FLUSH_AT") or "0")
        if fa > 0:
            kwargs["flush_at"] = fa
    except (TypeError, ValueError):
        pass
    try:
        kwargs["span_exporter"] = _otlp_exporter(pk, sk, host)
    except Exception:  # noqa: BLE001 — fall back to the SDK default, unmonitored
        log.warning("langfuse: could not build monitored exporter; using SDK default", exc_info=True)
    # The SDK keeps one client per public key and the first construction wins,
    # so this module must stay the only place that builds one.
    return Langfuse(**kwargs)


def test_langfuse_connection() -> tuple[bool, str]:
    """Ping Langfuse API with project keys (Basic auth: public_key, secret_key)."""
    if not _langfuse_enabled():
        return False, "LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY not set"
    base = _base_url()
    pk, sk = _env_val("LANGFUSE_PUBLIC_KEY"), _env_val("LANGFUSE_SECRET_KEY")
    health_paths = ("/api/public/health", "/api/public/projects")
    last_err = ""
    for path in health_paths:
        try:
            r = httpx.get(
                f"{base}{path}",
                auth=(pk, sk),
                timeout=15.0,
            )
            if r.status_code == 200:
                return True, f"OK {path} ({base})"
            last_err = f"{path}: HTTP {r.status_code} {r.text[:200]}"
        except Exception as e:
            last_err = f"{path}: {e}"
    return False, last_err or "request failed"


def _department_trace_tags(department: str) -> list[str]:
    d = (department or "").strip().replace(" ", "-")
    slug = "".join(c if c.isalnum() or c in "-_" else "_" for c in d)[:64]
    if not slug:
        slug = "unknown"
    return [f"dept:{slug}"]


# Task outcomes that Langfuse should show as errors, so a failed or timed-out
# task can be filtered by level there instead of read out of metadata.
_ERROR_STATUSES = frozenset({"failed", "timeout", "error", "blocked"})

# In-process export bookkeeping, surfaced by langfuse_health() (Doctor) so a
# broken export is visible in the app instead of failing silently.
# queued = observations handed to the SDK; exported = spans Langfuse accepted.
_STATS: dict[str, Any] = {
    "queued": 0, "exported": 0, "failed": 0,
    "last_ok_at": None, "last_error": None, "last_error_at": None,
}
_STATS_LOCK = threading.Lock()
_ERROR_LOG_INTERVAL_S = 1800.0
# None, not 0.0: time.monotonic() counts from host boot, so a 0.0 start
# suppressed the first failure on any host up for less than the interval.
_last_error_logged: float | None = None

_CLIENT: Any = None
_CLIENT_KEY: tuple[str, str, str] | None = None
_CLIENT_LOCK = threading.Lock()


def _shared_client() -> Any:
    """One SDK client per (keys, host); the SDK batches and exports spans in the background."""
    global _CLIENT, _CLIENT_KEY
    key = (_env_val("LANGFUSE_PUBLIC_KEY"), _env_val("LANGFUSE_SECRET_KEY"), _base_url())
    with _CLIENT_LOCK:
        if _CLIENT is None or _CLIENT_KEY != key:
            _CLIENT = get_langfuse_client()
            _CLIENT_KEY = key
        return _CLIENT


def _record_failure(error: str) -> None:
    """Count a failed emit or export; log at ERROR at most once per interval."""
    global _last_error_logged
    with _STATS_LOCK:
        _STATS["failed"] += 1
        _STATS["last_error"] = error[:300]
        _STATS["last_error_at"] = datetime.now(timezone.utc).isoformat()
        mono = time.monotonic()
        should_log = (_last_error_logged is None
                      or mono - _last_error_logged >= _ERROR_LOG_INTERVAL_S)
        if should_log:
            _last_error_logged = mono
    if should_log:
        # ERROR so it reaches the alerts feed: an export that failed silently
        # went unnoticed for weeks when Langfuse removed its legacy endpoints.
        log.error("langfuse: observation export failed: %s", error[:300])


def _record_export(ok: bool, count: int = 0, error: str = "") -> None:
    if not ok:
        _record_failure(error or "export failed")
        return
    with _STATS_LOCK:
        _STATS["exported"] += count
        _STATS["last_ok_at"] = datetime.now(timezone.utc).isoformat()


class _RecordingExporter:
    """SpanExporter wrapper: delegates, and records whether Langfuse took the batch."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def export(self, spans: Any) -> Any:
        from opentelemetry.sdk.trace.export import SpanExportResult

        try:
            result = self._inner.export(spans)
        except Exception as exc:
            _record_export(False, error=f"{type(exc).__name__}: {exc}")
            raise
        if result == SpanExportResult.SUCCESS:
            _record_export(True, count=len(spans))
        else:
            _record_export(False, error=(
                "OTLP export rejected by Langfuse (check keys and LANGFUSE_HOST; "
                "the opentelemetry logger has the HTTP status)"
            ))
        return result

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return self._inner.force_flush(timeout_millis)


def emit_stats() -> dict[str, Any]:
    """Snapshot of emit/export counts since process start."""
    with _STATS_LOCK:
        return dict(_STATS)


def public_stats() -> dict[str, Any]:
    """``emit_stats`` without the raw error text, for unauthenticated responses.

    The error text can carry exception detail from any observation; it stays in
    the server log (``_record_failure``) and the authenticated stats only.
    """
    st = emit_stats()
    st.pop("last_error", None)
    return st


_HEALTH_TTL_S = 600.0
_health_cache: tuple[float, dict[str, Any]] | None = None


def langfuse_health(*, refresh: bool = False) -> dict[str, Any]:
    """Configured? Keys accepted? Exports landing? Blocking; auth result cached 10 min."""
    global _health_cache
    if not _langfuse_enabled():
        return {"configured": False, "auth_ok": None, "auth_error": None, "stats": emit_stats()}
    now = time.monotonic()
    if refresh or _health_cache is None or now - _health_cache[0] > _HEALTH_TTL_S:
        auth_ok, auth_error = False, None
        try:
            lf = _shared_client()
            auth_ok = bool(lf is not None and lf.auth_check())
            if lf is None:
                auth_error = "client unavailable (langfuse package missing?)"
        except Exception as exc:  # noqa: BLE001 — a health probe reports, never raises
            code = getattr(exc, "status_code", None)
            auth_error = f"{type(exc).__name__}" + (f" (HTTP {code})" if code else "")
        _health_cache = (now, {"auth_ok": auth_ok, "auth_error": auth_error})
    return {"configured": True, **_health_cache[1], "stats": emit_stats()}


def _emit_langfuse_http_sync(
    *,
    email: str,
    department: str,
    key_id: str | None,
    model: str,
    messages: Any,
    output_text: str,
    prompt_tokens: int,
    completion_tokens: int,
    meta: dict[str, Any],
    task_name: str,
    session_id: str | None = None,
    prompt_id: str | None = None,
) -> None:
    """Record one generation through the SDK's OpenTelemetry exporter.

    The name is historical: this used to POST to ``/api/public/traces`` and
    ``/api/public/generations``, which Langfuse Cloud removed on 2026-11-16
    (they answer 404), so nothing reached Langfuse after that date. Raises on
    failure; callers treat telemetry as best-effort.
    """
    try:
        lf = _shared_client()
        if lf is None:
            raise RuntimeError("Langfuse client unavailable (keys unset or SDK missing)")
        from langfuse import propagate_attributes

        tags = _department_trace_tags(department)
        if session_id:
            tags = tags + [f"session:{session_id}"]
        if prompt_id:
            tags = tags + [f"prompt:{prompt_id}"]
        trace_meta = {"department": str(department)[:200]}
        if prompt_id:
            trace_meta["prompt_id"] = str(prompt_id)[:200]
        status = str(meta.get("status") or "").lower()
        level = "ERROR" if status in _ERROR_STATUSES else None
        status_message = str(meta.get("error") or status)[:500] if level else None
        with propagate_attributes(
            user_id=email, session_id=session_id, tags=tags,
            metadata=trace_meta, trace_name=task_name,
        ):
            gen = lf.start_observation(
                name=task_name,
                as_type="generation",
                model=model or "unknown",
                input=_truncate_for_langfuse(messages),
                output=_truncate_for_langfuse(output_text),
                metadata=meta,
                usage_details={
                    "input": int(prompt_tokens),
                    "output": int(completion_tokens),
                    "total": int(prompt_tokens) + int(completion_tokens),
                },
                level=level,
                status_message=status_message,
            )
            gen.end()
    except Exception as exc:
        _record_failure(f"{type(exc).__name__}: {exc}")
        raise
    with _STATS_LOCK:
        _STATS["queued"] += 1


# Backward-compatible alias
_emit_langfuse_http = _emit_langfuse_http_sync

# Agency observations are fire-and-forget telemetry emitted from coroutines
# (scheduler_tick every 20 s, the CEO cycle, task execution). The blocking POSTs ran on
# the event loop and held it for 2-4 s per call on Render, failing health checks. They
# now run on a small pool; when it is saturated an observation is dropped rather than
# queued without bound or blocking the caller.
_EMIT_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="langfuse-emit")
_EMIT_QUEUE_MAX = 100
_emit_pending = 0
_emit_lock = threading.Lock()


def _emit_in_background(**kwargs: Any) -> None:
    """Run ``_emit_langfuse_http(**kwargs)`` off the caller's thread; never raises."""
    global _emit_pending
    with _emit_lock:
        if _emit_pending >= _EMIT_QUEUE_MAX:
            log.debug("Langfuse emit queue full; dropping an agency observation")
            return
        _emit_pending += 1

    def run() -> None:
        global _emit_pending
        try:
            _emit_langfuse_http(**kwargs)
        except Exception as exc:  # noqa: BLE001 - telemetry must never raise
            log.debug("Langfuse agency observation emit failed (non-fatal): %s", exc)
        finally:
            with _emit_lock:
                _emit_pending -= 1

    try:
        _EMIT_POOL.submit(run)
    except RuntimeError:  # interpreter is shutting down
        with _emit_lock:
            _emit_pending -= 1


def _emit_sdk(
    lf: Any,
    *,
    email: str,
    department: str,
    model: str,
    session_id: str | None = None,
    prompt_id: str | None = None,
    messages: Any,
    output_text: str,
    prompt_tokens: int,
    completion_tokens: int,
    meta: dict[str, Any],
    task_name: str,
) -> None:
    msg_in = _truncate_for_langfuse(messages)
    out = _truncate_for_langfuse(output_text)
    tags = _department_trace_tags(department)
    if session_id:
        tags = tags + [f"session:{session_id}"]
    if prompt_id:
        tags = tags + [f"prompt:{prompt_id}"]
    trace_meta: dict[str, Any] = {"department": department}
    if prompt_id:
        trace_meta["prompt_id"] = prompt_id
    try:
        trace = lf.trace(
            name=task_name,
            user_id=email,
            metadata=trace_meta,
            tags=tags,
        )
    except TypeError:
        trace = lf.trace(
            name=task_name,
            user_id=email,
            metadata=trace_meta,
        )
    trace.generation(
        name=task_name,
        model=model or "unknown",
        input=msg_in,
        output=out,
        usage={
            "input": prompt_tokens,
            "output": completion_tokens,
            "total": prompt_tokens + completion_tokens,
        },
        metadata=meta,
    )
    # No flush(): the SDK sends in the background, and a flush would wait for every other chat's entries.


_local_client: tuple[str, Any] | None = None
_local_client_lock = threading.Lock()


def _store_local_row(model: str, prompt_tokens: int, completion_tokens: int, **fields: Any) -> None:
    """Store a proxied call's row for the dashboard. Runs in a worker thread; never raises."""
    global _local_client
    mongo_url = os.environ.get("MONGO_URL")
    if not mongo_url or not MongoClient:
        return
    try:
        from packages.ai.cost_tracker import cost_for_tokens
        from packages.ai.usage_ledger import COLLECTION, build_row

        row = build_row(model, prompt_tokens, completion_tokens, tag="gateway",
                        spend_usd=cost_for_tokens(model, prompt_tokens, completion_tokens), **fields)
        with _local_client_lock:
            if _local_client is None or _local_client[0] != mongo_url:
                _local_client = (mongo_url, MongoClient(mongo_url, serverSelectionTimeoutMS=2000))
            client = _local_client[1]
        client[os.environ.get("DB_NAME", "llm_wiki_dashboard")][COLLECTION].insert_one(row)
    except Exception as exc:  # noqa: BLE001 - metrics must never fail a request
        log.debug("Local metrics persistence failed: %s", exc)


def emit_chat_observation(
    *,
    email: str,
    department: str,
    key_id: str | None,
    model: str,
    messages: Any,
    output_text: str,
    prompt_tokens: int,
    completion_tokens: int,
    latency_ms: int = 0,
    ttft_ms: int = 0,
    routing_meta: dict[str, Any] | None = None,
    task_name: str = "chat completion",
    session_id: str | None = None,
    prompt_id: str | None = None,
    record_local: bool = True,
) -> None:
    """Record one generation in Langfuse (SDK first, then REST fallback).

    The dashboard's own row is stored first, with or without Langfuse;
    ``record_local=False`` skips it for calls the cost tracker already stored.

    Args:
        latency_ms:    Total wall-clock time from request receipt to last byte (ms).
        ttft_ms:       Time to first token (ms). 0 if not measured.
        routing_meta:  Optional dict from ``RoutingDecision.to_meta()`` — records
                       model selection mode, task category, selection source, etc.
                       Pass ``None`` to omit routing fields (legacy callers).
        task_name:     The name of the action (e.g. "chat completion", "agent planning").
    """
    if record_local:
        _store_local_row(
            model, prompt_tokens, completion_tokens, latency_ms=latency_ms, email=email,
            department=department, task_name=task_name,
            provider_id=str((routing_meta or {}).get("provider_id") or ""),
        )
    if not _langfuse_enabled():
        return
    cost_usd, eq = estimate_commercial_equivalent_usd(model, prompt_tokens, completion_tokens)

    # Real infrastructure cost (electricity + amortised hardware)
    infra_meta: dict[str, Any] = {}
    if latency_ms > 0:
        try:
            from infra_cost import compute_request_cost
            infra = compute_request_cost(latency_ms)
            infra_meta = infra.as_dict()
        except Exception:
            pass

    tokens_per_sec = 0.0
    if latency_ms > 0 and completion_tokens > 0:
        tokens_per_sec = round(completion_tokens / (latency_ms / 1000.0), 2)

    meta: dict[str, Any] = {
        "department": department,
        "local_model": model,
        "estimated_commercial_equivalent_usd": round(cost_usd, 6),
        "estimated_savings_vs_commercial_usd": round(cost_usd, 6),
        "latency_ms": latency_ms,
        "ttft_ms": ttft_ms,
        "tokens_per_sec": tokens_per_sec,
        **infra_meta,
    }
    if key_id:
        meta["key_id"] = key_id
    if eq:
        meta["commercial_reference_model"] = eq.commercial_name
    if routing_meta:
        meta.update(routing_meta)

    def _emit_http_only() -> None:
        try:
            _emit_langfuse_http(
                email=email,
                department=department,
                key_id=key_id,
                model=model,
                messages=messages,
                output_text=output_text,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                meta=meta,
                task_name=task_name,
                session_id=session_id,
                prompt_id=prompt_id,
            )
        except Exception as e:
            log.warning("Langfuse HTTP-only emit failed: %s", e)

    use_http = _env_val("LANGFUSE_USE_HTTP_ONLY").lower() in ("1", "true", "yes")
    if use_http:
        _emit_http_only()
        return

    lf = _shared_client()  # a client starts threads of its own, so never one per chat
    if lf is None:
        return
    # _emit_sdk uses the v2 client API (lf.trace). The v3+ SDK (the 4.x and 5.x
    # this repo installs) has no trace(), so every call raised, logged "SDK emit
    # failed" and fell back to HTTP anyway. Go straight to the working path.
    if not hasattr(lf, "trace"):
        _emit_http_only()
        return
    try:
        _emit_sdk(
            lf,
            email=email,
            department=department,
            model=model,
            session_id=session_id,
            prompt_id=prompt_id,
            messages=messages,
            output_text=output_text,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            meta=meta,
            task_name=task_name,
        )
    except Exception as e:
        log.info("Langfuse SDK emit failed, trying HTTP API: %s", e)
        try:
            _emit_langfuse_http(
                email=email,
                department=department,
                key_id=key_id,
                model=model,
                messages=messages,
                output_text=output_text,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                meta=meta,
                task_name=task_name,
                session_id=session_id,
                prompt_id=prompt_id,
            )
        except Exception as e2:
            log.warning("Langfuse HTTP fallback failed: %s", e2)


# ── Agency-wide observation emitter ──────────────────────────────────────────

def emit_agency_observation(
    *,
    operation: str,
    actor: str = "system",
    task_id: str | None = None,
    task_title: str | None = None,
    task_type: str | None = None,
    status: str = "ok",
    duration_ms: int = 0,
    model: str | None = None,
    input_text: str | None = None,
    output_text: str | None = None,
    metadata: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    """Record an agency platform operation in Langfuse.

    Unlike ``emit_chat_observation`` (which is chat-specific), this function
    traces ANY agency operation: CEO directives, task execution, SAM voice,
    workflow orchestrator phases, scheduler ticks, runtime dispatch, etc.

    The trace appears in Langfuse under the ``operation`` name with tags
    ``agency`` + the operation type, so you can filter the dashboard by
    agency subsystem.

    Args:
        operation:    Short name — "ceo_directive", "task_execute", "sam_voice",
                      "orchestrator_phase", "scheduler_tick", "runtime_dispatch"
        actor:        Who triggered it — "system", "ceo", "user", "scheduler"
        task_id:      Task ID if this is a task-related operation
        task_title:   Task title (truncated to 100 chars for readability)
        task_type:    Task type — "code_generation", "code_review", etc.
        status:       "ok", "failed", "blocked", "deferred", "skipped"
        duration_ms:  How long the operation took
        model:        LLM model used (if applicable)
        input_text:   Input prompt/instruction (truncated to 2000 chars)
        output_text:  Output result (truncated to 2000 chars)
        metadata:     Additional context dict
        error:        Error message if status="failed"
    """
    if not _langfuse_enabled():
        return

    # Build the metadata payload
    meta: dict[str, Any] = {
        "operation": operation,
        "actor": actor,
        "status": status,
        "source": "agency_platform",
        "trace_id": str(uuid.uuid4()),
    }
    if task_id:
        meta["task_id"] = task_id
    if task_title:
        meta["task_title"] = task_title[:100]
    if task_type:
        meta["task_type"] = task_type
    if model:
        meta["model"] = model
    if error:
        meta["error"] = error[:500]
    if metadata:
        meta.update(metadata)

    # Truncate input/output for Langfuse payload limits
    safe_input = _truncate_for_langfuse(input_text, 2000) if input_text else None
    safe_output = _truncate_for_langfuse(output_text, 2000) if output_text else None

    # Use the HTTP emitter directly (no LLM token counting needed for
    # agency operations — they're not chat completions)
    try:
        _emit_in_background(
            email=f"{actor}@agency.internal",
            department=operation,
            key_id=None,
            model=model or "agency-internal",
            messages=[{"role": "user", "content": safe_input or "(no input)"}],
            output_text=safe_output or "(no output)",
            prompt_tokens=0,
            completion_tokens=0,
            meta=meta,
            task_name=f"agency:{operation}",
        )
    except Exception as e:
        log.debug("Langfuse agency observation emit failed (non-fatal): %s", e)
