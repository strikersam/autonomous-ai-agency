"""packages/ai/inference_policy.py — local first, free second, paid only by explicit choice.

One rule set, applied at the two places a model request is dispatched:
``ProviderRouter._chat_completion`` (packages/ai/router.py) and the gateway's candidate
builder (packages/llm/router.py). Every agent, background worker, scheduled loop and
recovery path reaches a model through one of those, so none can bypass this module.

Each provider is classified twice, independently:

* **billing** — from ``config/llm/billing.yaml`` by provider id (and, for OpenRouter, by
  model id); an id the file does not know is ``local_free`` on a loopback or private
  endpoint and ``unknown_billing`` anywhere else.
* **locality** — from the endpoint host alone: loopback, a private address, a
  single-label (container) name or a ``.local``/``.internal``/``.lan`` name is local.
  A tunnel (ngrok, cloudflared) is not: the request crosses a third party.

The mode (``packages.config.inference_settings.privacy_mode``) then decides:

* ``local_only``: local endpoint AND ``local_free``.
* ``local_first_free_cloud``: ``local_free`` or ``cloud_free_tier``; local endpoints are
  tried first.
* ``explicit_paid``: no filtering here, except for providers marked ``needs_paid_access`` in
  the billing file while paid access is off; the existing paid gates (``ALLOW_PAID_BRAIN``,
  the stored provider policy, ``allow_commercial_fallback``) still apply.

A policy that cannot be read fails closed to ``local_only``.
"""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import re
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterable, TypeVar
from urllib.parse import urlparse

import yaml

from packages.config import inference_settings as cfg

log = logging.getLogger("qwen-proxy")

LOCAL_FREE = "local_free"
CLOUD_FREE_TIER = "cloud_free_tier"
PROMOTIONAL_CREDIT = "promotional_credit"
PAID = "paid"
UNKNOWN_BILLING = "unknown_billing"
BILLING_CLASSES = (LOCAL_FREE, CLOUD_FREE_TIER, PROMOTIONAL_CREDIT, PAID, UNKNOWN_BILLING)

_BILLING_FILE = Path(__file__).resolve().parents[2] / "config" / "llm" / "billing.yaml"
_LOCAL_SUFFIXES = (".local", ".internal", ".lan", ".localhost")
_LOCAL_NAMES = {"localhost", "host.docker.internal", "ip6-localhost"}

_registry: dict[str, dict[str, Any]] | None = None

T = TypeVar("T")


@dataclass(frozen=True)
class Classification:
    """How one provider (and model) is billed and where its endpoint lives."""

    provider_id: str
    billing: str
    local: bool
    host: str
    source: str  # "registry" | "endpoint" | "model"

    def as_dict(self) -> dict[str, Any]:
        """JSON form for the dashboard."""
        return {"provider_id": self.provider_id, "billing": self.billing,
                "local": self.local, "host": self.host, "source": self.source}


@dataclass(frozen=True)
class Decision:
    """Whether the active mode permits a provider, and why."""

    allowed: bool
    reason: str
    classification: Classification


# Used only when billing.yaml cannot be read: inference daemons that never forward a
# prompt elsewhere by themselves. Anything else on a local host (a LiteLLM or other
# proxy, which can forward to paid clouds) is then unknown_billing, not local_free.
# Trusted by provider id: an operator who points one of these at a proxy is trusted too.
# The ids are billing.yaml's local rows.
_BUILTIN_LOCAL_DAEMONS = ("ollama", "lmstudio", "vllm", "localai", "local-brain",
                          "llama-server", "colibri")
# The ids ProviderRouter.from_env creates. billing.yaml has no row for them, so a readable
# file judges them by host (local_free only on a local host); an unreadable file must not
# be more permissive than that, so they keep the host check rather than a trusted row.
_HOST_CHECKED_DAEMONS = ("ollama-local", "ollama-windows-server")

# Ollama serves "cloud" models (names ending in -cloud or :cloud) through the same local
# daemon, but runs them on ollama.com: the prompt leaves the machine. Their billing terms
# are not recorded here, so they are unknown_billing (refused unless explicit_paid).
_OLLAMA_CLOUD_SUFFIXES = ("-cloud", ":cloud")


def _is_hosted_model(model: str | None) -> bool:
    name = str(model or "").strip().lower()
    return name.endswith(_OLLAMA_CLOUD_SUFFIXES)


def _load_registry() -> dict[str, dict[str, Any]]:
    """Billing rows keyed by every id and alias. An unreadable file yields no rows (fail closed)."""
    global _registry
    if _registry is not None:
        return _registry
    rows: dict[str, dict[str, Any]] = {}
    try:
        data = yaml.safe_load(_BILLING_FILE.read_text(encoding="utf-8")) or {}
        for pid, row in (data.get("providers") or {}).items():
            if not isinstance(row, dict) or row.get("billing") not in BILLING_CLASSES:
                log.warning("billing.yaml: ignoring %s (missing or unknown billing)", pid)
                continue
            entry = {**row, "id": str(pid)}
            for key in [str(pid), *[str(a) for a in row.get("aliases") or []]]:
                rows[key.lower()] = entry
    except Exception:
        log.exception("billing.yaml could not be read; only built-in local daemons stay local_free")
        rows = {pid: {"id": pid, "billing": LOCAL_FREE} for pid in _BUILTIN_LOCAL_DAEMONS}
        rows["__unreadable__"] = {"id": "__unreadable__", "billing": UNKNOWN_BILLING}
    _registry = rows
    return rows


def reset_cache() -> None:
    """Forget the parsed billing file (tests)."""
    global _registry
    _registry = None


def billing_rows() -> list[dict[str, Any]]:
    """The billing file's rows, one per provider (aliases folded), for the dashboard."""
    seen: dict[str, dict[str, Any]] = {}
    for row in _load_registry().values():
        seen.setdefault(row["id"], row)
    return sorted(seen.values(), key=lambda r: r["id"])


_NUMERIC_LABEL = re.compile(r"^(0x[0-9a-f]+|[0-9]+)$")


def is_local_host(host: str) -> bool:
    """True for loopback, private, link-local, container-local and ``.local`` style names."""
    host = (host or "").strip().lower().strip("[]")
    if not host:
        return False
    if host in _LOCAL_NAMES or host.endswith(_LOCAL_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if _NUMERIC_LABEL.match(host):
            # "134744072" or "0x8080808" is an IPv4 address to a resolver (8.8.8.8),
            # not a LAN name: never local.
            return False
        return "." not in host  # a single label is a container or LAN name
    return ip.is_loopback or ip.is_private or ip.is_link_local


def classify(provider_id: str, base_url: str = "", model: str | None = None) -> Classification:
    """Billing and locality of *provider_id* at *base_url* serving *model*."""
    pid = (provider_id or "").strip().lower()
    host = (urlparse(base_url or "").hostname or "").lower()
    local = is_local_host(host)
    registry = _load_registry()
    if _is_hosted_model(model):
        return Classification(pid, UNKNOWN_BILLING, local, host, "model")
    row = registry.get(pid)
    if row is None:
        unreadable = "__unreadable__" in registry
        trusted = not unreadable or pid in _HOST_CHECKED_DAEMONS
        billing = LOCAL_FREE if local and trusted else UNKNOWN_BILLING
        return Classification(pid, billing, local, host, "endpoint")
    suffix = row.get("free_model_suffix")
    if suffix and model and str(model).endswith(str(suffix)):
        return Classification(pid, CLOUD_FREE_TIER, local, host, "model")
    free_models = row.get("free_models")
    if free_models is not None:
        # The row's billing holds only for the listed models; any other model (or none
        # named) has not been verified free and is treated as possibly paid.
        full = str(model or "").strip().lower()
        names = {full, full.rsplit("/", 1)[-1]}
        listed = {str(m).strip().lower() for m in free_models}
        billing = row["billing"] if names & listed else UNKNOWN_BILLING
        return Classification(pid, billing, local, host, "model")
    return Classification(pid, row["billing"], local, host, "registry")


def _lacks_paid_access(c: Classification) -> bool:
    """Whether the billing file wants paid access for this provider and it is switched off.

    The host counts too: a provider saved on the dashboard is keyed by the name typed there.
    """
    rows = [r for r in _load_registry().values() if r.get("needs_paid_access")]
    if not any(c.provider_id == r["id"] or (c.host and c.host.rstrip(".") == r.get("host")) for r in rows):
        return False
    from services.brain_failover import paid_providers_allowed

    return not paid_providers_allowed()


def decide(c: Classification, mode: str | None = None) -> Decision:
    """Apply *mode* (default: the live one) to a classification."""
    mode = mode or cfg.privacy_mode()
    if mode == cfg.EXPLICIT_PAID:
        if _lacks_paid_access(c):
            return Decision(False, "needs paid access, which is switched off", c)
        return Decision(True, "explicit_paid permits every provider", c)
    if mode == cfg.LOCAL_FIRST_FREE_CLOUD:
        if c.billing in (LOCAL_FREE, CLOUD_FREE_TIER):
            return Decision(True, f"{c.billing} is allowed under {mode}", c)
        return Decision(False, f"{c.billing} needs explicit_paid (mode {mode})", c)
    if c.local and c.billing == LOCAL_FREE:
        return Decision(True, "local inference", c)
    where = "a local endpoint" if c.local else f"remote host {c.host or '?'}"
    return Decision(False, f"local_only blocks {c.billing} at {where}", c)


def permits(provider_id: str, base_url: str = "", model: str | None = None) -> bool:
    """Shorthand: does the live mode allow this provider and model?"""
    return decide(classify(provider_id, base_url, model)).allowed


def canonical_id(provider_id: str) -> str:
    """billing.yaml's id for *provider_id* (aliases resolved); unknown ids unchanged."""
    pid = (provider_id or "").strip().lower()
    return str((_load_registry().get(pid) or {}).get("id") or pid)


def free_models(provider_id: str) -> list[str]:
    """The only models of *provider_id* that are free, when billing.yaml names them."""
    row = _load_registry().get((provider_id or "").strip().lower()) or {}
    return [str(m) for m in row.get("free_models") or []]


def filter_providers(
    providers: Iterable[T], model: str | None = None,
) -> tuple[list[T], list[tuple[str, str]]]:
    """Split ``ProviderConfig``-like objects into (allowed, [(provider_id, reason)]).

    A provider is kept when its default model, the requested *model* or one of its
    listed free models is permitted; the caller must still check each model it actually sends (``permits``), since a
    kept provider can serve a model the mode forbids.

    Order is kept, except that under ``local_first_free_cloud`` local endpoints move to
    the front. Under ``explicit_paid`` only providers that lack paid access are left out.
    """
    items = list(providers)
    mode = cfg.privacy_mode()
    allowed: list[tuple[bool, T]] = []
    blocked: list[tuple[str, str]] = []
    for p in items:
        pid = str(getattr(p, "provider_id", "") or "")
        url = str(getattr(p, "base_url", "") or "")
        d = decide(classify(pid, url, getattr(p, "default_model", None)), mode)
        if not d.allowed and model:
            requested = decide(classify(pid, url, model), mode)
            d = requested if requested.allowed else d
        if not d.allowed:
            free = (decide(classify(pid, url, m), mode) for m in free_models(pid))
            d = next((f for f in free if f.allowed), d)
        if d.allowed:
            allowed.append((d.classification.local, p))
        else:
            blocked.append((d.classification.provider_id, d.reason))
    if mode == cfg.LOCAL_FIRST_FREE_CLOUD:
        allowed.sort(key=lambda pair: 0 if pair[0] else 1)  # stable: keeps priority order
    if blocked:
        log.info("inference policy (%s) blocked: %s", mode,
                 ", ".join(f"{pid} ({why})" for pid, why in blocked))
    return [p for _, p in allowed], blocked


def local_first(items: Iterable[T], base_url_of: Callable[[T], str]) -> list[T]:
    """*items* with local endpoints first under ``local_first_free_cloud``.

    A stable partition: the caller's order (strategy, readiness) is kept inside each
    group. Other modes return the list unchanged (``local_only`` is all local already).
    """
    items = list(items)
    if cfg.privacy_mode() != cfg.LOCAL_FIRST_FREE_CLOUD:
        return items
    def _is_local(item: T) -> bool:
        return is_local_host((urlparse(base_url_of(item) or "").hostname or "").lower())
    return [i for i in items if _is_local(i)] + [i for i in items if not _is_local(i)]


def describe() -> dict[str, Any]:
    """The active policy for the Providers screen and the CI policy endpoint."""
    mode = cfg.privacy_mode()
    return {
        "privacy_mode": mode,
        "privacy_mode_valid": cfg.privacy_mode_is_valid(),
        "modes": list(cfg.PRIVACY_MODES),
        "allow_free_cloud": mode in (cfg.LOCAL_FIRST_FREE_CLOUD, cfg.EXPLICIT_PAID),
        "allow_paid_by_mode": mode == cfg.EXPLICIT_PAID,
        "billing_classes": list(BILLING_CLASSES),
        "billing": billing_rows(),
    }


# ── Bounded concurrency for local inference servers ───────────────────────────
# A local GPU serves one or two requests efficiently; twenty concurrent requests only
# queue inside the server and time out. One limiter per local endpoint, sized by
# LOCAL_MODEL_MAX_CONCURRENCY. The control is live: every request reads the current
# value, and a lowered limit holds back queued requests until enough holders finish.
# Remote providers are not limited here (the traffic director and their own 429s
# handle that).
class _Limiter:
    """At most ``capacity`` holders, where capacity may change while requests wait.

    One counter for active requests and one queue for waiting ones, so a lowered
    capacity applies to everyone, including requests that queued before the change
    (swapping in a new semaphore would let those enter through the old one).
    """

    def __init__(self) -> None:
        self.active = 0
        self.cond = asyncio.Condition()

    async def acquire(self, capacity: Callable[[], int]) -> None:
        """Wait for a slot; *capacity* is read again every time this waiter wakes."""
        async with self.cond:
            self.cond.notify_all()  # a raised limit may admit other waiters now
            await self.cond.wait_for(lambda: self.active < max(1, int(capacity())))
            self.active += 1

    async def release(self) -> None:
        async with self.cond:
            self.active -= 1
            self.cond.notify_all()


_slots: dict[tuple[int, str], _Limiter] = {}


@contextlib.asynccontextmanager
async def local_slot(provider_id: str, base_url: str) -> AsyncIterator[None]:
    """Hold one request slot on *base_url* when it is a local endpoint; else no-op."""
    host = (urlparse(base_url or "").hostname or "").lower()
    if not is_local_host(host):
        yield
        return
    key = (id(asyncio.get_running_loop()), (base_url or "").rstrip("/").lower())
    limiter = _slots.setdefault(key, _Limiter())
    await limiter.acquire(cfg.local_model_max_concurrency)
    try:
        yield
    finally:
        await asyncio.shield(limiter.release())
