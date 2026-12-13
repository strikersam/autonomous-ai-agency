"""Langfuse export goes through the SDK's OTLP path and its failures are visible.

Regression (production 2026-12): Langfuse Cloud removed the legacy
/api/public/traces, /generations and /ingestion trace endpoints on 2026-11-16,
so every observation 404'd and the project showed 0 observations. The emit
helper swallowed the error and /api/observability/diag still said "emitted".
"""
from __future__ import annotations

import asyncio
import logging
import uuid

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import backend.server as server
import langfuse_obs as lo


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch):
    monkeypatch.setattr(lo, "_STATS", {
        "queued": 0, "exported": 0, "failed": 0,
        "last_ok_at": None, "last_error": None, "last_error_at": None,
    })
    monkeypatch.setattr(lo, "_last_error_logged", None)
    monkeypatch.setattr(lo, "_health_cache", None)
    monkeypatch.setattr(lo, "_CLIENT", None)
    monkeypatch.setattr(lo, "_CLIENT_KEY", None)


def _sdk_client(monkeypatch):
    """A real SDK client exporting to memory, through the recording wrapper."""
    from langfuse import Langfuse

    mem = InMemorySpanExporter()
    # The SDK caches one client per public key; a unique key isolates each test.
    client = Langfuse(public_key=f"pk-lf-{uuid.uuid4().hex}", secret_key="sk-lf-test",  # nosec B106 — test fixture
                      host="http://127.0.0.1:9", span_exporter=lo._RecordingExporter(mem))
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    monkeypatch.setattr(lo, "get_langfuse_client", lambda: client)
    return client, mem


def _emit(status: str, **extra) -> None:
    lo._emit_langfuse_http_sync(
        email="ops@example.test", department="task_execute", key_id=None, model="m",
        messages=[{"role": "user", "content": "hi"}], output_text="out",
        prompt_tokens=3, completion_tokens=4,
        meta={"status": status, "task_id": "t1", **extra},
        task_name="agency:task_execute", session_id="s1",
    )


def test_failed_task_exports_error_level_generation(monkeypatch) -> None:
    client, mem = _sdk_client(monkeypatch)
    _emit("timeout", error="Execution timed out after 600s")
    client.flush()
    (span,) = mem.get_finished_spans()
    a = span.attributes
    assert span.name == "agency:task_execute"
    assert a["langfuse.observation.type"] == "generation"
    assert a["langfuse.observation.level"] == "ERROR"
    assert a["langfuse.observation.status_message"] == "Execution timed out after 600s"
    assert a["user.id"] == "ops@example.test"
    assert a["session.id"] == "s1"
    assert "dept:task_execute" in a["langfuse.trace.tags"]
    assert lo.emit_stats()["exported"] == 1
    assert lo.emit_stats()["queued"] == 1


def test_successful_task_is_not_marked_error(monkeypatch) -> None:
    client, mem = _sdk_client(monkeypatch)
    _emit("completed")
    client.flush()
    (span,) = mem.get_finished_spans()
    assert "langfuse.observation.level" not in span.attributes


class _Inner:
    def __init__(self, result):
        self.result = result

    def export(self, spans):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def shutdown(self):
        pass

    def force_flush(self, timeout_millis=30_000):
        return True


def test_rejected_export_is_counted_and_logged_once(caplog) -> None:
    exp = lo._RecordingExporter(_Inner(SpanExportResult.FAILURE))
    with caplog.at_level(logging.ERROR, logger="qwen-proxy"):
        exp.export([object()])
        exp.export([object()])
    st = lo.emit_stats()
    assert st["failed"] == 2 and st["exported"] == 0
    assert "rejected by Langfuse" in st["last_error"]
    errors = [r for r in caplog.records if "export failed" in r.getMessage()]
    assert len(errors) == 1  # rate-limited: the alerts feed is not flooded


def test_first_failure_logs_on_a_freshly_booted_host(caplog, monkeypatch) -> None:
    # Regression: the limiter started at 0.0 and monotonic() counts from boot,
    # so a CI runner or container up < 30 min never logged its first failure.
    monkeypatch.setattr(lo.time, "monotonic", lambda: 60.0)
    with caplog.at_level(logging.ERROR, logger="qwen-proxy"):
        lo._record_failure("boom")
    assert [r for r in caplog.records if "export failed" in r.getMessage()]


def test_export_exception_is_counted_and_reraised() -> None:
    exp = lo._RecordingExporter(_Inner(ConnectionError("refused")))
    with pytest.raises(ConnectionError):
        exp.export([object()])
    assert lo.emit_stats()["failed"] == 1


def test_emit_without_client_raises_and_counts(monkeypatch) -> None:
    monkeypatch.setattr(lo, "get_langfuse_client", lambda: None)
    with pytest.raises(RuntimeError):
        _emit("failed")
    assert lo.emit_stats()["failed"] == 1


def test_health_unconfigured(monkeypatch) -> None:
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    assert lo.langfuse_health()["configured"] is False


def test_health_reports_rejected_keys_without_detail(monkeypatch) -> None:
    class _Unauthorized(Exception):
        status_code = 401

    class _Client:
        def auth_check(self):
            raise _Unauthorized("headers: {...} body: secret-ish detail")

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    monkeypatch.setattr(lo, "get_langfuse_client", lambda: _Client())
    h = lo.langfuse_health()
    assert h["auth_ok"] is False
    assert h["auth_error"] == "_Unauthorized (HTTP 401)"


def _doctor_check(monkeypatch, health: dict) -> dict:
    monkeypatch.setattr(lo, "langfuse_health", lambda **_: health)
    return asyncio.run(server._langfuse_doctor_check()).model_dump()


def _stats(**kw) -> dict:
    base = {"queued": 0, "exported": 0, "failed": 0,
            "last_ok_at": None, "last_error": None, "last_error_at": None}
    return {**base, **kw}


def test_doctor_passes_when_keys_accepted_and_exports_land(monkeypatch) -> None:
    c = _doctor_check(monkeypatch, {"configured": True, "auth_ok": True, "auth_error": None,
                                    "stats": _stats(exported=5, last_ok_at="2026-12-13T08:00:00")})
    assert c["status"] == "pass" and "5 spans exported" in c["detail"]


def test_doctor_warns_when_latest_export_failed(monkeypatch) -> None:
    c = _doctor_check(monkeypatch, {"configured": True, "auth_ok": True, "auth_error": None,
                                    "stats": _stats(exported=5, failed=1, last_error="boom",
                                                    last_ok_at="2026-12-13T08:00:00",
                                                    last_error_at="2026-12-13T09:00:00")})
    assert c["status"] == "warn" and "failed at 2026-12-13T09:00:00" in c["detail"]
    assert "boom" not in c["detail"]  # served by /api/doctor/public: no raw error text


def test_doctor_warns_when_keys_rejected(monkeypatch) -> None:
    c = _doctor_check(monkeypatch, {"configured": True, "auth_ok": False,
                                    "auth_error": "UnauthorizedError (HTTP 401)", "stats": _stats()})
    assert c["status"] == "warn" and "HTTP 401" in c["detail"]


def test_public_doctor_includes_langfuse_check(monkeypatch) -> None:
    monkeypatch.setattr(lo, "langfuse_health", lambda **_: {
        "configured": True, "auth_ok": True, "auth_error": None, "stats": _stats()})
    resp = TestClient(server.app, raise_server_exceptions=False).get("/api/doctor/public")
    assert resp.status_code == 200, resp.text
    lf = next(c for c in resp.json()["checks"] if c["id"] == "langfuse")
    assert lf["status"] == "pass"


def test_diag_probe_hides_error_text_and_reports_mixed_batches_as_unconfirmed(monkeypatch) -> None:
    # The diag endpoint is public; and a background batch that succeeds while
    # the diagnostic span fails must not read as "exported".
    _, mem = _sdk_client(monkeypatch)
    monkeypatch.setattr(lo, "langfuse_health", lambda **_: {
        "configured": True, "auth_ok": True, "auth_error": None, "stats": lo.emit_stats()})

    def _emit(**_kw):
        lo._record_export(True, 3)                     # unrelated batch lands
        lo._record_failure("ConnectionError: secret-ish host detail")  # ours fails
    monkeypatch.setattr(lo, "_emit_langfuse_http_sync", _emit)
    out = server._langfuse_diag_probe()
    assert out["test_trace_emitted"] is None and out["message"].startswith("Unconfirmed")
    assert "last_error" not in out["export_stats"]
    assert "secret-ish" not in str(out)


def test_diag_probe_reports_real_export(monkeypatch) -> None:
    client, mem = _sdk_client(monkeypatch)
    monkeypatch.setattr(client, "auth_check", lambda: True)
    out = server._langfuse_diag_probe()
    assert out["auth_ok"] is True
    assert out["test_trace_emitted"] is True
    assert [s.name for s in mem.get_finished_spans()] == ["diag-test-trace"]


def test_diag_probe_reports_rejected_export(monkeypatch) -> None:
    from langfuse import Langfuse

    client = Langfuse(public_key=f"pk-lf-{uuid.uuid4().hex}", secret_key="sk-lf-test",  # nosec B106 — test fixture
                      host="http://127.0.0.1:9",
                      span_exporter=lo._RecordingExporter(_Inner(SpanExportResult.FAILURE)))
    monkeypatch.setattr(client, "auth_check", lambda: True)
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    monkeypatch.setattr(lo, "get_langfuse_client", lambda: client)
    out = server._langfuse_diag_probe()
    assert out["test_trace_emitted"] is False
    assert "FAILED" in out["message"]
