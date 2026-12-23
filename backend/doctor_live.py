"""Live doctor: send one real, tiny completion to every configured brain provider.

``POST /api/doctor/live`` answers the question the other doctors cannot: "does
this key actually produce an answer right now?". ``/api/doctor/public`` reads
configuration and breaker state, and ``/api/doctor/network`` checks reachability
only; neither sends a request, so a rejected key or a retired model looks
healthy until real traffic hits it.

Providers come from the brain failover registry (``services/brain_failover``),
the chain the agency actually routes through. A provider is probed when its key
is set, including a paid provider that is off because paid access is disabled.
That case is reported as ``in_chain=False`` so the operator can see that the key
works and why the provider still is not serving.

The probe is ``services.brain_liveness.probe_model_liveness``, the same call the
BrainCard switch makes. Admin-only because every run spends tokens.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

log = logging.getLogger("qwen-proxy")

# Bound concurrent probes so one run never opens a burst of provider requests.
_MAX_CONCURRENT = 6

Verdict = Literal[
    "ok", "rate_limited", "key_rejected", "model_missing", "failed", "not_configured",
    "policy_blocked",
]

_ADVICE: dict[str, str] = {
    "ok": "Answered a real request.",
    "rate_limited": "The key works but the provider is out of capacity (HTTP 429).",
    "key_rejected": "The provider refused the key or this model for it (HTTP 401/403).",
    "model_missing": "The provider no longer serves this model (HTTP 404/410).",
    "failed": "No usable answer (error, timeout or unreachable).",
    "not_configured": "No API key set for this provider.",
    "policy_blocked": "Not sent: the inference privacy mode does not allow this provider.",
}
_CLOUDFLARE_ADVICE = "Needs both CLOUDFLARE_API_TOKEN and a valid CLOUDFLARE_ACCOUNT_ID."
_UNPROBED = ("not_configured", "policy_blocked")


class LiveProbe(BaseModel):
    """One provider's live result. Never carries a key, a base URL or raw error text."""

    provider_id: str
    name: str
    tier: str
    model: str
    key_present: bool
    in_chain: bool
    verdict: Verdict
    status_code: int | None = None
    latency_ms: int | None = None
    detail: str = ""


class LiveDoctorReport(BaseModel):
    """Result of one live check across the brain providers."""

    ready: bool
    ok: int
    probed: int
    in_chain: int
    providers: list[LiveProbe] = []
    run_at: str


def verdict_for(status_code: int | None, live: bool) -> Verdict:
    """Map a probe outcome to a verdict. A 401/403 is not "ok", unlike liveness."""
    if status_code is None:
        return "ok" if live else "failed"
    if 200 <= status_code < 300:
        return "ok"
    if status_code == 429:
        return "rate_limited"
    if status_code in (401, 403):
        return "key_rejected"
    if status_code in (404, 410):
        return "model_missing"
    return "failed"


def _chain_detail(spec_tier: str, key_present: bool, in_chain: bool) -> str:
    if in_chain or not key_present:
        return ""
    if spec_tier == "paid":
        return "Not in the failover chain: paid providers are off (Allow paid)."
    return "Not in the failover chain."


async def _probe_one(
    spec: dict[str, Any],
    chain: dict[str, Any],
    key_present: bool,
    probe: Callable[..., Awaitable[Any]],
    gate: asyncio.Semaphore,
) -> LiveProbe:
    pid = str(spec["id"])
    info = chain.get(pid)
    model = str(getattr(info, "default_model", "") or spec.get("default_model") or "")
    base = dict(
        provider_id=pid, name=str(spec.get("name") or pid), tier=str(spec.get("tier") or ""),
        model=model, key_present=key_present, in_chain=info is not None,
    )
    if not key_present and info is None:
        advice = _CLOUDFLARE_ADVICE if pid == "cloudflare" else _ADVICE["not_configured"]
        return LiveProbe(**base, verdict="not_configured", detail=advice)
    # A probe is a real request: it obeys the same privacy mode as agency traffic.
    if spec.get("policy_allowed") is False:
        return LiveProbe(**base, verdict="policy_blocked", detail=_ADVICE["policy_blocked"])
    # The chain's URL when it has one, else the registry's configured URL, so an
    # off-chain provider is probed at the endpoint the operator set.
    url = (getattr(info, "base_url", "") if info is not None else "") or spec.get("resolved_base_url", "")
    kwargs = {"base_url": url} if url else {}
    recheck = spec.get("policy_recheck")
    try:
        async with gate:
            # Re-ask after the wait: the mode may have tightened while queued.
            if callable(recheck) and not recheck():
                return LiveProbe(**base, verdict="policy_blocked", detail=_ADVICE["policy_blocked"])
            result = await probe(pid, model, **kwargs)
    except Exception:  # the probe never raises by contract; treat a breach as a failure
        log.exception("Live doctor probe raised for %s", pid)
        return LiveProbe(**base, verdict="failed", detail=_ADVICE["failed"])
    verdict = verdict_for(getattr(result, "status_code", None), bool(getattr(result, "live", False)))
    note = _chain_detail(base["tier"], key_present, base["in_chain"])
    return LiveProbe(
        **base,
        verdict=verdict,
        status_code=getattr(result, "status_code", None),
        latency_ms=getattr(result, "elapsed_ms", None),
        detail=" ".join(part for part in (_ADVICE[verdict], note) if part),
    )


async def build_live_report(
    specs: Iterable[dict[str, Any]],
    chain_providers: Iterable[Any],
    key_present: Callable[[str], bool],
    probe: Callable[..., Awaitable[Any]],
) -> LiveDoctorReport:
    """Probe every provider in *specs* whose key is set or that is in the chain."""
    chain = {str(p.id): p for p in chain_providers}
    gate = asyncio.Semaphore(_MAX_CONCURRENT)
    specs = list(specs)
    results = await asyncio.gather(*(
        _probe_one(s, chain, key_present(str(s["id"])) or str(s["id"]) in chain, probe, gate)
        for s in specs
    ))
    probed = [r for r in results if r.verdict not in _UNPROBED]
    ok_in_chain = sum(1 for r in probed if r.verdict == "ok" and r.in_chain)
    order = {"ok": 0, "rate_limited": 1, "key_rejected": 2, "model_missing": 3, "failed": 4,
             "policy_blocked": 5, "not_configured": 6}
    return LiveDoctorReport(
        ready=ok_in_chain > 0,
        ok=sum(1 for r in probed if r.verdict == "ok"),
        probed=len(probed),
        in_chain=sum(1 for r in results if r.in_chain),
        providers=sorted(results, key=lambda r: (order[r.verdict], not r.in_chain, r.provider_id)),
        run_at=datetime.now(timezone.utc).isoformat(),
    )


def _default_sources() -> tuple[list[dict[str, Any]], list[Any], Callable[[str], bool], Any]:
    from backend.provider_keys import spec_key_present
    from services.brain_failover import _PROVIDER_REGISTRY, get_failover_manager
    from services.brain_liveness import probe_model_liveness

    chain = get_failover_manager().get_providers()
    specs = [_resolve_spec(s, {str(p.id): p for p in chain}) for s in _PROVIDER_REGISTRY]
    by_id = {str(s["id"]): s for s in specs}
    return (specs, chain, lambda pid: spec_key_present(by_id.get(pid, {"id": pid})),
            probe_model_liveness)


def _resolve_spec(spec: dict[str, Any], chain: dict[str, Any]) -> dict[str, Any]:
    """Copy *spec* with its configured URL and the privacy-mode verdict for a probe."""
    from packages.ai.brain_config import env_value, with_cloudflare_account

    pid = str(spec["id"])
    info = chain.get(pid)
    url = (getattr(info, "base_url", "") if info is not None else "") or (
        with_cloudflare_account(
            env_value(spec.get("base_url_env")) or str(spec.get("default_base_url") or "")))
    model = str(getattr(info, "default_model", "") or spec.get("default_model") or "")

    def check() -> bool:
        return _policy_permits(pid, url, model)

    return {**spec, "resolved_base_url": url, "policy_allowed": check(), "policy_recheck": check}


def _policy_permits(pid: str, url: str, model: str) -> bool:
    """The live privacy-mode verdict for one probe; an unreadable policy fails closed."""
    from packages.ai import inference_policy

    try:
        return bool(inference_policy.permits(pid, url, model))
    except Exception:  # fail closed, as dispatch does
        log.exception("Live doctor: privacy policy check failed for %s", pid)
        return False


def build_doctor_live_router(
    require_admin: Callable[..., Awaitable[dict]],
    sources: Callable[[], tuple[list[dict[str, Any]], list[Any], Callable[[str], bool], Any]] = _default_sources,
) -> APIRouter:
    """Return the admin-only ``/api/doctor/live`` router."""
    api = APIRouter()

    @api.post("/api/doctor/live", response_model=LiveDoctorReport)
    async def doctor_live(_admin: dict = Depends(require_admin)) -> LiveDoctorReport:
        """Send one tiny real completion to each configured brain provider."""
        try:
            from fastapi.concurrency import run_in_threadpool

            # The registry build can read the paid policy from storage: keep it off the loop.
            specs, chain, key_present, probe = await run_in_threadpool(sources)
            return await build_live_report(specs, chain, key_present, probe)
        except Exception:
            log.exception("Live doctor failed")
            raise HTTPException(status_code=500, detail="Live check failed")

    return api
