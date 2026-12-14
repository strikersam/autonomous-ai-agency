"""packages/ai/local_inference.py — what this machine can run, and what is running.

Read only, except ``warm_up``, which an operator calls explicitly. Nothing here
downloads a model, ever: recommendations name models the operator may pull and the
command to do it, and installed models are only loaded on request, and only when the
model fits in the memory that is free right now.

* ``hardware()``          RAM, CPU and platform (psutil). GPU memory is not read here:
                          there is no portable query; Ollama's ``/api/ps`` reports what
                          loaded models actually occupy in VRAM.
* ``probe(provider)``     one local endpoint from ``config/llm/providers.yaml``
                          (tier ``local``): reachable, installed and loaded models,
                          capabilities (Ollama ``/api/show``: tools, vision, thinking,
                          embedding), context length; failures are classified.
* ``recommend(...)``      per role, the best installed model that has the needed
                          capability and fits in memory; else a suggestion to pull.
* ``status()``            all of it, for ``GET /api/providers/local-status``.
"""
from __future__ import annotations

import asyncio
import logging
import platform
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import BaseModel, Field

from packages.ai import inference_policy

log = logging.getLogger("qwen-proxy")

PROBE_TIMEOUT_S = 4.0
_CLIENT_TIMEOUT = httpx.USE_CLIENT_DEFAULT  # a request with no timeout of its own
WARM_TIMEOUT_S = 300.0
GIB = 1024 ** 3
# Fraction of free memory a model may take; the rest is left for the OS, the KV
# cache and other processes.
FIT_FRACTION = 0.8

UNREACHABLE, TIMEOUT, UNAUTHORIZED, NOT_FOUND, HTTP_ERROR, BAD_RESPONSE = (
    "unreachable", "timeout", "unauthorized", "not_found", "http_error", "bad_response")


class LocalModel(BaseModel):
    name: str
    size_bytes: int | None = None
    parameter_size: str | None = None
    quantization: str | None = None
    capabilities: list[str] = Field(default_factory=list)
    context_length: int | None = None
    loaded: bool = False
    vram_bytes: int | None = None


class EndpointStatus(BaseModel):
    provider_id: str
    kind: str
    base_url: str
    enabled: bool
    local_host: bool
    reachable: bool = False
    failure: str | None = None
    detail: str | None = None
    models: list[LocalModel] = Field(default_factory=list)
    max_concurrency: int | None = None


class Hardware(BaseModel):
    platform: str
    cpu_logical: int | None = None
    cpu_physical: int | None = None
    ram_total_bytes: int | None = None
    ram_available_bytes: int | None = None
    gpu: str = "not detected here; see loaded models' vram_bytes"


class RoleRecommendation(BaseModel):
    role: str
    needs: list[str]
    model: str | None = None
    provider_id: str | None = None
    reason: str
    suggest_pull: str | None = None


class LocalStatus(BaseModel):
    hardware: Hardware
    endpoints: list[EndpointStatus]
    recommendations: list[RoleRecommendation]
    privacy_mode: str
    never_downloads: bool = True


@dataclass(frozen=True)
class Role:
    name: str
    needs: tuple[str, ...]
    prefer_large: bool
    # A pull suggestion when nothing installed fits: (model, approx download GiB).
    suggestions: tuple[tuple[str, float], ...]


ROLES: tuple[Role, ...] = (
    Role("planner", ("completion", "tools"), True,
         (("qwen3:30b-a3b", 19.0), ("qwen3:14b", 9.3), ("qwen3:8b", 5.2))),
    Role("coder", ("completion", "tools"), True,
         (("qwen3-coder:30b", 19.0), ("qwen2.5-coder:14b", 9.0), ("qwen2.5-coder:7b", 4.7))),
    Role("reviewer", ("completion",), True,
         (("qwen3:14b", 9.3), ("qwen3:8b", 5.2))),
    Role("summariser", ("completion",), False,
         (("qwen3:4b", 2.6), ("llama3.2:3b", 2.0))),
    Role("embedding", ("embedding",), False,
         (("nomic-embed-text", 0.3),)),
)


def hardware() -> Hardware:
    """RAM, CPU and platform of this host. Never raises."""
    hw = Hardware(platform=f"{platform.system()} {platform.machine()}")
    try:
        import psutil

        mem = psutil.virtual_memory()
        hw.ram_total_bytes, hw.ram_available_bytes = int(mem.total), int(mem.available)
        hw.cpu_logical = psutil.cpu_count(logical=True)
        hw.cpu_physical = psutil.cpu_count(logical=False)
    except Exception:
        log.debug("local inference: psutil unavailable", exc_info=True)
    return hw


def _failure(exc: BaseException) -> tuple[str, str]:
    if isinstance(exc, httpx.TimeoutException):
        return TIMEOUT, "no answer within the probe timeout"
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        kind = UNAUTHORIZED if code in (401, 403) else NOT_FOUND if code == 404 else HTTP_ERROR
        return kind, f"HTTP {code}"
    if isinstance(exc, (httpx.ConnectError, httpx.NetworkError)):
        return UNREACHABLE, "connection refused or host unreachable"
    return BAD_RESPONSE, type(exc).__name__


async def _get_json(client: httpx.AsyncClient, url: str,
                    headers: dict[str, str] | None = None, timeout: Any = _CLIENT_TIMEOUT) -> Any:
    resp = await client.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _ollama_root(base_url: str) -> str:
    root = base_url.rstrip("/")
    return root[:-3] if root.endswith("/v1") else root


async def _ollama_models(client: httpx.AsyncClient, root: str,
                         headers: dict[str, str] | None = None, *, only: str | None = None,
                         timeout: Any = _CLIENT_TIMEOUT) -> list[LocalModel]:
    """Installed models. With *only*, just that one and no ``/api/show`` (a fit check
    needs size and load state, not capabilities)."""
    tags = await _get_json(client, f"{root}/api/tags", headers, timeout)
    ps = await _get_json(client, f"{root}/api/ps", headers, timeout)
    loaded = {m.get("name"): m for m in ps.get("models", [])}
    models = []
    for m in tags.get("models", []):
        details = m.get("details") or {}
        name = str(m.get("name"))
        if only is not None and name != only:
            continue
        model = LocalModel(name=name, size_bytes=m.get("size"),
                           parameter_size=details.get("parameter_size"),
                           quantization=details.get("quantization_level"),
                           loaded=name in loaded, vram_bytes=(loaded.get(name) or {}).get("size_vram"))
        if only is None:
            await _ollama_show(client, root, model, headers)
        models.append(model)
    return models


async def _ollama_show(client: httpx.AsyncClient, root: str, model: LocalModel,
                       headers: dict[str, str] | None = None) -> None:
    """Fill capabilities and context length from ``/api/show``; leaves them empty on error."""
    try:
        resp = await client.post(f"{root}/api/show", json={"model": model.name}, headers=headers)
        resp.raise_for_status()
        info = resp.json()
    except Exception:
        return
    model.capabilities = sorted(str(c) for c in info.get("capabilities") or [])
    for key, value in (info.get("model_info") or {}).items():
        if key.endswith(".context_length") and isinstance(value, int):
            model.context_length = value


def _host(base_url: str) -> str:
    return (httpx.URL(base_url).host or "").lower()


def _auth(provider: Any) -> dict[str, str] | None:
    """The provider's configured key as a Bearer header (LM Studio, vLLM with --api-key)."""
    from packages.llm.keys import resolve_keys

    keys = resolve_keys(list(getattr(provider, "key_env", None) or []))
    return {"Authorization": f"Bearer {keys[0]}"} if keys else None


def _same_machine(host: str) -> bool:
    """Loopback only: the one case where this process's free memory is the model host's."""
    import ipaddress

    if host in ("localhost", "ip6-localhost"):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


async def probe(provider: Any, client: httpx.AsyncClient | None = None, *,
                only: str | None = None, timeout: Any = _CLIENT_TIMEOUT) -> EndpointStatus:
    """Probe one configured local endpoint. Never raises; a failure is classified.

    The provider's configured key is sent as a Bearer header (an Ollama behind a proxy
    that needs one). *only* and *timeout* narrow it to one model for a fit check.
    """
    base = str(getattr(provider, "base_url", "") or "")
    status = EndpointStatus(
        provider_id=provider.id, kind=provider.kind, base_url=base,
        enabled=bool(provider.enabled), max_concurrency=getattr(provider, "max_concurrency", None),
        local_host=False)
    if not base:
        status.failure, status.detail = NOT_FOUND, "no base URL configured"
        return status
    try:
        status.local_host = inference_policy.is_local_host(_host(base))
    except (ValueError, httpx.InvalidURL) as exc:  # a malformed URL is classified, not raised
        status.failure, status.detail = NOT_FOUND, f"invalid base URL: {exc}"[:200]
        return status
    own = client is None
    client = client or httpx.AsyncClient(timeout=PROBE_TIMEOUT_S, follow_redirects=False)
    try:
        if provider.kind == "ollama":
            status.models = await _ollama_models(client, _ollama_root(base), _auth(provider),
                                                 only=only, timeout=timeout)
        else:
            data = await _get_json(client, f"{base.rstrip('/')}/models", _auth(provider), timeout)
            status.models = [LocalModel(name=str(m.get("id")), capabilities=["completion"])
                             for m in data.get("data", []) if m.get("id")]
        status.reachable = True
    except Exception as exc:  # classified, never raised
        status.failure, status.detail = _failure(exc)
    finally:
        if own:
            await client.aclose()
    return status


def _params_b(model: LocalModel) -> float:
    raw = (model.parameter_size or "").upper().rstrip("B")
    try:
        return float(raw)
    except ValueError:
        return float((model.size_bytes or 0) / GIB)


def _fits(model: LocalModel, available: int | None) -> bool:
    if model.loaded:
        return True
    if not available or not model.size_bytes:
        return True  # unknown: still recommended; warm_up refuses to load it
    return model.size_bytes <= available * FIT_FRACTION


def recommend(endpoints: list[EndpointStatus], hw: Hardware) -> list[RoleRecommendation]:
    """The installed model each role should use; a pull suggestion when none fits."""
    out = []
    for role in ROLES:
        candidates = [(e, m) for e in endpoints if e.reachable and e.local_host for m in e.models
                      if all(n in m.capabilities for n in role.needs) and _fits(m, hw.ram_available_bytes)]
        if candidates:
            ranked = sorted(candidates, key=lambda c: (c[1].loaded, _params_b(c[1]) * (1 if role.prefer_large else -1)),
                            reverse=True)
            e, m = ranked[0]
            out.append(RoleRecommendation(role=role.name, needs=list(role.needs), model=m.name,
                                          provider_id=e.provider_id,
                                          reason=("already loaded" if m.loaded else "installed and fits in free memory")))
            continue
        out.append(_suggest(role, hw))
    return out


def _suggest(role: Role, hw: Hardware) -> RoleRecommendation:
    budget = (hw.ram_available_bytes or 0) * FIT_FRACTION / GIB
    pick = next((name for name, gib in role.suggestions if not budget or gib <= budget), None)
    reason = (f"no installed model with {', '.join(role.needs)} fits; nothing is downloaded "
              "automatically" if pick else "no suggested model fits in the free memory")
    return RoleRecommendation(role=role.name, needs=list(role.needs), reason=reason,
                              suggest_pull=f"ollama pull {pick}" if pick else None)


def local_providers() -> list[Any]:
    """Every ``tier: local`` provider of the gateway config (enabled or not)."""
    from packages.llm.config import load_config

    return [p for p in load_config().providers.values() if p.tier == "local"]


async def status(providers: list[Any] | None = None,
                 client: httpx.AsyncClient | None = None) -> LocalStatus:
    """Hardware, every local endpoint's state, and per role recommendations."""
    hw = await asyncio.to_thread(hardware)
    providers = local_providers() if providers is None else providers
    endpoints = list(await asyncio.gather(*(probe(p, client) for p in providers)))
    from packages.config import inference_settings

    return LocalStatus(hardware=hw, endpoints=endpoints, recommendations=recommend(endpoints, hw),
                       privacy_mode=inference_settings.privacy_mode())


class WarmUpRefused(Exception):
    """The model is unknown, not local, or would not fit in free memory."""


async def _checked(provider: Any, model: str, client: httpx.AsyncClient | None) -> tuple[Any, Any]:
    """Probe the endpoint and check that *model* may be loaded now: (state, model entry)."""
    if provider.kind != "ollama":
        raise WarmUpRefused("warm-up is supported for Ollama endpoints only")
    # Short probe timeout and the one model only: this also runs while a slot is held.
    state = await probe(provider, client, only=model, timeout=PROBE_TIMEOUT_S)
    if not state.reachable or not state.local_host:
        raise WarmUpRefused(f"endpoint not usable: {state.failure or 'not a local host'}")
    if not _same_machine(_host(state.base_url)):
        # The memory check reads this machine; for a server elsewhere on the network it
        # would check the wrong machine, so loading there is left to its operator.
        raise WarmUpRefused("warm-up only loads models on this machine (a loopback endpoint)")
    match = next((m for m in state.models if m.name == model), None)
    if match is None:
        raise WarmUpRefused("model is not installed; it is never downloaded from here")
    hw = await asyncio.to_thread(hardware)
    if not match.loaded and (not hw.ram_available_bytes or not match.size_bytes):
        raise WarmUpRefused("free memory or model size is unknown; not loading it blind")
    if not _fits(match, hw.ram_available_bytes):
        raise WarmUpRefused("model is larger than the free memory allows")
    return state, match


async def warm_up(provider: Any, model: str, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Load *model* on a local Ollama endpoint (operator request only) after a fit check.

    The check runs once to refuse early, and again after the request slot is held: a
    warm-up that queued behind another load must see the memory that load left free.
    """
    state, match = await _checked(provider, model, client)
    if match.loaded:
        return {"model": model, "loaded": True, "already": True}
    own = client is None
    client = client or httpx.AsyncClient(timeout=WARM_TIMEOUT_S, follow_redirects=False)
    try:
        # A warm-up is a request like any other: it takes a slot (LOCAL_MODEL_MAX_CONCURRENCY).
        async with inference_policy.local_slot(provider.id, state.base_url):
            state, match = await _checked(provider, model, client)  # fresh, under the slot
            if match.loaded:
                return {"model": model, "loaded": True, "already": True}
            resp = await client.post(f"{_ollama_root(state.base_url)}/api/generate",
                                     json={"model": model, "prompt": "", "keep_alive": "10m"},
                                     headers=_auth(provider))
        resp.raise_for_status()
    except WarmUpRefused:
        raise
    except Exception as exc:
        kind, detail = _failure(exc)
        raise WarmUpRefused(f"warm-up failed: {kind} ({detail})") from exc
    finally:
        if own:
            await client.aclose()
    return {"model": model, "loaded": True, "already": False}
