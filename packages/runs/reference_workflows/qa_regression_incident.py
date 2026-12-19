"""packages/runs/reference_workflows/qa_regression_incident.py — durable QA investigation (demo).

A regression pipeline fails after a (synthetic) e-commerce deployment. The composition,
run by ``packages.runs.worker.CompositionWorker`` so it survives a worker being killed:

  intake (qa-coordinator)
  -> specialists, in parallel: triage (quality-analyst), correlate (release-analyst),
     evidence (evidence-collector)
  -> root_cause (root-cause-analyst): one tool call per application defect on a LOCAL
     model through ``ProviderRouter`` (so PROVIDER_PRIVACY_MODE applies); no allowed
     provider -> ``RetryLater``, the run waits without holding a worker
  -> consolidate (evidence-aggregator) -> verify (independent verifier)
  -> approve (a person) -> publish (one ledgered side effect: the report is written to
     ``.data/qa-outbox/<run_id>.json``, reconciled by content digest on recovery).

``mode="deterministic"`` replaces the model with rules and says so in every output; it
exists for CI, never presented as model output. Fixture data only — no customer data.
Every step execution is recorded as a ``step_executed`` event on its child run, so a
crash demo can count executions across processes.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from packages.runs import worker as run_worker
from packages.runs.composition import (ChildJob, ChildOutcome, CompositionSpec, FailurePolicy,
                                       RetryLater, Step)
from packages.runs.operations import DONE, NOT_DONE, OperationLedger, register_reconciler
from packages.runs.reference_workflows.common import StepDispatcher, verdict
from packages.runs.reference_workflows.models import FailureClass, FailureFinding, QualityReport
from packages.runs.reference_workflows.qa_investigation import CiFailure, classify, report_defects
from packages.runs.store import FencedOut, RunStore

WORKFLOW = "reference.qa_regression_incident"
PUBLISH_TOOL = "qa_publish_report"
OUTBOX = Path(__file__).resolve().parents[3] / ".data" / "qa-outbox"
_MAX_MODEL_CALLS = 3


class PwFailure(BaseModel):
    """One failed Playwright test of the synthetic storefront."""

    spec: str
    test: str
    error: list[str]
    retry_passed: bool | None = None


class Commit(BaseModel):
    sha: str
    message: str
    files: list[str]


class Regression(BaseModel):
    """The fixture: a deployment and the regression run that followed it."""

    deployment: str = "storefront@2026.12.14-1"
    commits: list[Commit] = Field(default_factory=lambda: [
        Commit(sha="a1c9e02", message="pricing: stack loyalty discount with promo codes",
               files=["src/pricing/discount.ts", "src/pricing/discount.test.ts"]),
        Commit(sha="b77d310", message="cart: show item count badge from server total",
               files=["src/cart/CartBadge.tsx"]),
        Commit(sha="c0f4a11", message="docs: update README", files=["README.md"])])
    failures: list[PwFailure] = Field(default_factory=lambda: [
        PwFailure(spec="tests/checkout/total.spec.ts", test="checkout total applies 10% promo",
                  error=["AssertionError: expected 90.00 got 100.00 in #order-total"]),
        PwFailure(spec="tests/cart/badge.spec.ts", test="cart badge counts items",
                  error=["AssertionError: expected '3' but was '0' for [data-test=cart-badge]"]),
        PwFailure(spec="tests/search/debounce.spec.ts", test="search debounces input",
                  error=["TimeoutError: locator.fill exceeded 5000ms"], retry_passed=True),
        PwFailure(spec="tests/catalog/images.spec.ts", test="product images load",
                  error=["ECONNRESET talking to cdn.storefront.test"]),
    ])


class RootCause(BaseModel):
    """What the root cause tool call must return."""

    test: str
    cause: str
    confidence: float = Field(ge=0.0, le=1.0)


_TOOL = {"type": "function", "function": {
    "name": "record_root_cause", "description": "Record the root cause of one failed test.",
    "parameters": {"type": "object", "required": ["test", "cause", "confidence"], "properties": {
        "test": {"type": "string"}, "cause": {"type": "string"},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1}}}}}


def _area(path: str) -> str:
    parts = Path(path).parts
    return parts[1] if len(parts) > 2 and parts[0] in ("tests", "src") else parts[0]


def correlate(fixture: Regression) -> dict[str, list[str]]:
    """Failed test -> commits that touched the same feature area (checkout counts as pricing)."""
    alias = {"checkout": "pricing"}
    out: dict[str, list[str]] = {}
    for f in fixture.failures:
        area = alias.get(_area(f.spec), _area(f.spec))
        out[f.test] = [c.sha for c in fixture.commits if any(_area(p) == area for p in c.files)]
    return out


def spec(_store: RunStore | None = None, data: dict[str, Any] | None = None) -> CompositionSpec:
    """The composition; ``deadline_s`` from the input bounds the whole run."""
    data = data or {}
    specialists = Step(key="specialists", title="Specialist analysis", kind="group",
                       mode="parallel", policy=FailurePolicy.REQUIRE_ALL, steps=[
        Step(key="triage", title="Classify each failure", agent_id="quality-analyst"),
        Step(key="correlate", title="Correlate with the deployment", agent_id="release-analyst"),
        Step(key="evidence", title="Collect evidence", agent_id="evidence-collector")])
    return CompositionSpec(name=WORKFLOW, deadline_s=data.get("deadline_s") or 6 * 3600, steps=[
        Step(key="intake", title="Plan the investigation", agent_id="qa-coordinator"),
        specialists,
        Step(key="root_cause", title="Root cause (local model)", agent_id="root-cause-analyst"),
        Step(key="consolidate", title="Consolidate findings", agent_id="evidence-aggregator"),
        Step(key="verify", title="Independent verification", agent_id="verifier"),
        Step(key="approve", title="Approve publishing the report", kind="approval"),
        Step(key="publish", title="Publish the report", agent_id="publisher")])


class IncidentWorkflow:
    """The executor: one coroutine per step key."""

    def __init__(self, store: RunStore, data: dict[str, Any]) -> None:
        self.store, self.data = store, data
        self.fixture = Regression()
        self.dispatch = StepDispatcher(store, {
            "intake": self._intake, "triage": self._triage, "correlate": self._correlate,
            "evidence": self._evidence, "root_cause": self._root_cause,
            "consolidate": self._consolidate, "verify": self._verify, "publish": self._publish})

    async def __call__(self, job: ChildJob) -> ChildOutcome:
        await self.store.append_event(job.run_id, "step_executed", {
            "step": job.step.key, "pid": os.getpid()}, actor=job.step.agent_id)
        return await self.dispatch(job)

    async def _intake(self, job: ChildJob) -> ChildOutcome:
        return ChildOutcome(success=True, output={
            "deployment": self.fixture.deployment, "failed_tests": len(self.fixture.failures),
            "plan": ["classify failures", "correlate with deployment", "collect evidence",
                     "root cause of application defects", "consolidate", "verify",
                     "approval", "publish"]})

    async def _triage(self, job: ChildJob) -> ChildOutcome:
        rows = []
        for f in self.fixture.failures:
            klass, why = classify(CiFailure(test=f.test, log=f.error, retry_passed=f.retry_passed))
            rows.append({"test": f.test, "classification": klass.value, "reason": why,
                         "evidence": f.error if klass is not FailureClass.INCONCLUSIVE else []})
        return ChildOutcome(success=True, output={"rows": rows})

    async def _correlate(self, job: ChildJob) -> ChildOutcome:
        return ChildOutcome(success=True, output={"by_test": correlate(self.fixture),
                                                  "deployment": self.fixture.deployment})

    async def _evidence(self, job: ChildJob) -> ChildOutcome:
        link = await self.dispatch.store_json(job, "playwright-failures.json",
                                              self.fixture.model_dump(mode="json"))
        return ChildOutcome(success=True, output={"artifact": link})

    async def _root_cause(self, job: ChildJob) -> ChildOutcome:
        hold = min(max(float(self.data.get("hold_s") or 0), 0.0), 120.0)
        if hold:  # demo only: a window to kill the worker in deterministic mode
            await asyncio.sleep(hold)
        rows = job.prior["triage"]["rows"]
        links = job.prior["correlate"]["by_test"]
        defects = [r for r in rows if r["classification"] == FailureClass.APPLICATION_DEFECT.value]
        causes, calls = [], []
        for row in defects[:_MAX_MODEL_CALLS]:
            commits = [c for c in self.fixture.commits if c.sha in links.get(row["test"], [])]
            cause, call = await self._one_cause(job, row, commits)
            causes.append(cause)
            if call:
                calls.append(call)
        mode = "deterministic (no model)" if self._deterministic() else "local model"
        return ChildOutcome(success=True, output={"mode": mode, "root_causes": causes,
                                                  "model_calls": calls}, steps=len(calls) or 1)

    def _deterministic(self) -> bool:
        return self.data.get("mode") == "deterministic"

    async def _one_cause(self, job: ChildJob, row: dict[str, Any],
                         commits: list[Commit]) -> tuple[dict[str, Any], dict[str, Any] | None]:
        hint = "; ".join(f"{c.sha} {c.message} ({', '.join(c.files)})" for c in commits) or "none"
        if self._deterministic():
            return {"test": row["test"], "cause": f"regression from: {hint}", "confidence": 0.5,
                    "source": "rule"}, None
        prompt = (f"Playwright test '{row['test']}' failed after deployment "
                  f"{self.fixture.deployment}. Error: {' '.join(row['evidence'])}. Commits in "
                  f"that area: {hint}. Call record_root_cause once for this test.")
        return await _ask_model(self.store, job, row["test"], prompt, str(self.data.get("model") or ""))

    async def _consolidate(self, job: ChildJob) -> ChildOutcome:
        rows = job.prior["triage"]["rows"]
        findings = [FailureFinding.model_validate(r) for r in rows]
        counts: dict[str, int] = {}
        for f in findings:
            counts[f.classification.value] = counts.get(f.classification.value, 0) + 1
        report = QualityReport(pipeline=f"playwright/{self.fixture.deployment}",
                               total_failures=len(findings), findings=findings, counts=counts,
                               verdict_note=job.prior["root_cause"]["mode"])
        body = {"report": report.model_dump(mode="json"),
                "correlation": job.prior["correlate"]["by_test"],
                "root_causes": job.prior["root_cause"]["root_causes"],
                "evidence": job.prior["evidence"]["artifact"]}
        link = await self.dispatch.store_json(job, "qa-incident-report.json", body)
        return ChildOutcome(success=True, output={**body, "artifact": link})

    async def _verify(self, job: ChildJob) -> ChildOutcome:
        body = job.prior.get("consolidate") or {}
        try:
            report = QualityReport.model_validate(body.get("report"))
        except ValidationError:
            return verdict(["report parsed"], ["the report is missing or malformed"], [])
        defects = report_defects(report, [f.test for f in self.fixture.failures], "failed")
        # a record with an empty cause is no diagnosis (a model that answered with nothing)
        causes = {c["test"] for c in body.get("root_causes", [])
                  if str(c.get("cause") or "").strip()}
        for f in report.findings:
            if f.classification is FailureClass.APPLICATION_DEFECT:
                if not body.get("correlation", {}).get(f.test):
                    defects.append(f"{f.test}: application defect with no correlated change")
                if f.test not in causes:
                    defects.append(f"{f.test}: application defect with no root cause")
        return verdict(["every failure classified with evidence",
                        "every application defect correlated to a commit",
                        "every application defect has a root cause"],
                       defects, [body.get("artifact", "")])

    async def _publish(self, job: ChildJob) -> ChildOutcome:
        body = (job.prior.get("consolidate") or {})
        payload = json.dumps({k: body.get(k) for k in ("report", "root_causes", "correlation")},
                             sort_keys=True, indent=2)
        target = OUTBOX / f"{job.parent_run_id}.json"
        ref = await publish_once(self.store, job.parent_run_id, target, payload)
        return ChildOutcome(success=True, output={"published": str(target), "op": ref})


async def _ask_model(store: RunStore, job: ChildJob, test: str, prompt: str,
                     model: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """One bounded tool call through ProviderRouter; RetryLater when no provider is allowed."""
    from packages.ai.router import ProviderConfig, ProviderFallbackError, ProviderRouter
    from packages.config.inference_settings import ollama_probe_base_url

    router = ProviderRouter([ProviderConfig(provider_id="ollama", type="openai",
                                            base_url=ollama_probe_base_url() + "/v1",
                                            default_model=model)])
    payload = {"model": model, "temperature": 0, "max_tokens": 900, "reasoning_effort": "low",
               "messages": [{"role": "user", "content": prompt}], "tools": [_TOOL]}
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]
    await store.append_event(job.run_id, "model_request_started", {
        "requested_model": model, "fingerprint": fingerprint, "test": test})
    started = time.time()
    try:
        result = await router.chat_completion(payload, max_retries=1, provider_timeout_sec=240)
    except ProviderFallbackError as exc:
        await store.append_event(job.run_id, "model_request_failed", {
            "fingerprint": fingerprint, "error": str(exc)[:300]})
        raise RetryLater(f"no allowed model provider: {str(exc)[:200]}", retry_after_s=30) from exc
    data = result.response.json()
    call = {"provider": result.provider.provider_id, "resolved_model": result.model,
            "latency_s": round(time.time() - started, 1), "usage": data.get("usage") or {},
            "fingerprint": fingerprint}
    await store.update(job.run_id, {"requested_model": model, "resolved_model": result.model})
    await store.append_event(job.run_id, "model_request_completed", call)
    return _parse_cause(data, test), call


def _parse_cause(data: dict[str, Any], test: str) -> dict[str, Any]:
    """The validated tool call, or the model's text marked unvalidated."""
    message = ((data.get("choices") or [{}])[0].get("message") or {})
    for tc in message.get("tool_calls") or []:
        fn = tc.get("function") or {}
        if fn.get("name") != "record_root_cause":
            continue
        try:
            cause = RootCause.model_validate(json.loads(fn.get("arguments") or "{}"))
        except (ValueError, ValidationError):
            continue
        return {**cause.model_dump(), "test": test, "source": "tool_call"}
    return {"test": test, "cause": str(message.get("content") or "")[:500], "confidence": 0.0,
            "source": "unvalidated_text"}


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _publish_reconciler(op: Any) -> str:
    """Did the publish land? The outbox file with the recorded digest says so."""
    path = Path(str(op.target.get("path", "")))
    if not path.is_file():
        return NOT_DONE  # repeat safe: writing the file again is idempotent
    return DONE if _digest(path.read_text(encoding="utf-8")) == op.target.get("sha256") else NOT_DONE


register_reconciler(PUBLISH_TOOL, _publish_reconciler, repeat_safe=True)


async def publish_once(store: RunStore, run_id: str, target: Path, payload: str) -> str:
    """Write the report once, under the worker's fence; skip if a committed publish exists."""
    lease = run_worker.current_lease()
    if lease is None:
        raise FencedOut("publish needs the worker's lease")
    ledger = OperationLedger(store)
    digest = _digest(payload)
    for op in await ledger.list(run_id):
        if op.tool == PUBLISH_TOOL and op.state.value == "committed" and op.target.get("sha256") == digest:
            return op.op_id  # already published by an earlier attempt: never repeat
    remaining = await lease.remaining_s()
    op = await ledger.begin(run_id, PUBLISH_TOOL, {"path": str(target)},
                            {"path": str(target), "sha256": digest}, lease.token, 10,
                            lease_remaining_s=remaining)
    # Only the slow part (writing a per-attempt temporary file) runs in a thread. The
    # replace that makes the report visible runs here, with no await between the
    # ownership check and it, so a cancelled or fenced-out attempt never publishes.
    tmp = target.with_name(f"{target.name}.{_digest(op.op_id)[:16]}.tmp")  # op ids hold ':'
    abandoned = threading.Event()
    try:
        await asyncio.to_thread(_prepare, tmp, payload, abandoned)
        if await lease.remaining_s() <= 0:
            raise FencedOut(f"run {run_id}: lease lost before the report was published")
        os.replace(tmp, target)  # atomic: a crash never leaves half a report
    except BaseException as exc:
        abandoned.set()  # a thread still writing removes its own file (see _prepare)
        with contextlib.suppress(OSError):  # Windows: the thread may still hold it open
            tmp.unlink(missing_ok=True)
        await asyncio.shield(ledger.fail(op, f"{type(exc).__name__}: {exc}"))
        raise
    if not await _record_commit(ledger, op, str(target)):
        # Settled meanwhile (a replacement worker reconciled it): success only if that
        # settlement says this same publish landed.
        now = next((o for o in await ledger.list(run_id) if o.op_id == op.op_id), None)
        if now is None or now.state.value != "committed":
            raise FencedOut(f"operation {op.op_id} was settled by another worker")
    return op.op_id


async def _record_commit(ledger: OperationLedger, op: Any, result_ref: str) -> bool:
    """Commit a publish that already landed, even if this attempt is cancelled meanwhile.

    The report is visible from ``os.replace`` on, so the commit must not be abandoned
    halfway: a cancellation waits for the commit to finish, then propagates.
    """
    commit = asyncio.ensure_future(ledger.commit(op, result_ref=result_ref))
    try:
        return await asyncio.shield(commit)
    except asyncio.CancelledError:
        await asyncio.wait({commit})
        raise


def _prepare(tmp: Path, payload: str, abandoned: threading.Event) -> None:
    """Write the temporary file; remove it again if the attempt was abandoned meanwhile.

    The flag is checked after the write, so whichever of the two sides runs last (this
    thread or the cancelled attempt's cleanup) removes the file.
    """
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(payload, encoding="utf-8")
    if abandoned.is_set():
        tmp.unlink(missing_ok=True)


def factory(store: RunStore, data: dict[str, Any]) -> tuple[CompositionSpec, IncidentWorkflow]:
    """The worker registry entry."""
    return spec(store, data), IncidentWorkflow(store, data)


run_worker.register_workflow(WORKFLOW, factory, version="1")
