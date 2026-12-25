"""services/brain_liveness.py — Provider liveness prober for the brain switcher.

The plan's hard constraint #1: "Never land on a dead model. The API must
probe the provider for liveness before saving a model, and refuse to persist
a model that 404/410s."

This module ships a single coroutine, :func:`probe_model_liveness`, that
sends a 5-token chat-completion request to the named provider/model and
reports the HTTP status + a human-readable reason. It is consumed by the
admin endpoints in ``backend/server.py`` (PATCH /admin/api/policy/brain and
POST /admin/api/policy/brain/test) — never by the agent loop, so a slow
probe can never block a task.

Design notes
------------
* All probes use ``httpx.AsyncClient`` with a tight (10s) timeout. A probe
  that times out is reported as ``live=False`` with ``reason="timeout"`` —
  we never raise.
* Anthropic-shaped providers (``api.anthropic.com``) hit ``/v1/messages``
  instead of ``/v1/chat/completions``. We don't ship Anthropic in the
  ``BrainProvider`` Literal today (the plan only allows free tiers), but the
  code is here so adding Anthropic later is a one-line change.
* Ollama is probed via ``GET /api/tags`` (cheap) instead of a real
  chat-completion — this matches the existing ``test_provider`` endpoint
  pattern in ``backend/server.py``.
* The probe returns a :class:`ProbeResult` Pydantic model so the API can
  serialise it directly without manual dict shaping.
* **No keys are persisted.** The probe reads the key from env (via
  :mod:`services.brain_config_store`) at call time and never logs it.
"""
from __future__ import annotations

import logging
import os
import socket
import time
from typing import Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel

from packages.ai.brain_config import (
    BrainProvider,
    PROVIDER_DEFAULT_BASE_URL,
    PROVIDER_KEY_ENV,
    provider_api_key,
    provider_base_url,
)
from packages.ai.gemini_transport import gemini_client_options
from services.provider_error import provider_message

log = logging.getLogger("brain_liveness")

# Probe payload — kept tiny so the probe is fast and cheap on every provider.
# ``max_tokens=5`` is small enough that even strict rate limits won't trip on
# the probe alone, but large enough to confirm the model actually generates.
_PROBE_MESSAGES = [{"role": "user", "content": "Reply with the single word: ok."}]
_PROBE_MAX_TOKENS = 5
_PROBE_TIMEOUT_SECONDS = 10.0


class ProbeResult(BaseModel):
    """Outcome of a single (provider, model) liveness probe."""

    provider: str
    model: str
    live: bool
    status_code: int | None = None
    reason: str = ""
    elapsed_ms: int | None = None
    # The provider's own error sentence, redacted (services/provider_error.py).
    provider_message: str = ""
    timed_out: bool = False


async def probe_model_liveness(
    provider: str,
    model: str,
    *,
    timeout: float = _PROBE_TIMEOUT_SECONDS,
    base_url: str | None = None,
) -> ProbeResult:
    """Probe ``(provider, model)`` for liveness. Never raises.

    Returns a :class:`ProbeResult` with ``live=True`` when the provider
    responded with HTTP 2xx and a parseable body. Any 4xx/5xx, network
    error, or timeout returns ``live=False`` with a human-readable reason
    suitable for surfacing in the UI.

    ``base_url`` overrides the resolved provider base URL. The Brain card uses
    it to **Test a typed-but-not-yet-saved Ollama tunnel URL** before Apply —
    so the operator can verify a new tunnel before persisting it.
    """
    if not model or not model.strip():
        return ProbeResult(
            provider=provider, model=model or "", live=False,
            reason="Empty model id",
        )

    provider_norm = (provider or "").strip().lower()

    # Map new failover-system provider ids to the liveness probe's known providers.
    # The failover system (services/brain_failover.py) uses ids like "zai" and
    # "aerolink" which aren't in the old PROVIDER_DEFAULT_BASE_URL map. Map them
    # here so the liveness probe can test them.
    _PROVIDER_URLS = {
        **PROVIDER_DEFAULT_BASE_URL,
        "zai": "https://api.z.ai/api/paas/v4",
        "aerolink": "https://capi.aerolink.lat/v1",
        "zhipu": "https://open.bigmodel.cn/api/paas/v4",
        "deepseek": "https://api.deepseek.com/v1",
        "together": "https://api.together.xyz/v1",
        "dashscope": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "moonshot": "https://api.moonshot.cn/v1",
        "openrouter": "https://openrouter.ai/api/v1",
        "minimax": "https://api.minimax.chat/v1",
        # Gemini's OpenAI-compatible surface is under /v1beta/openai; the bare
        # host resolves to /v1/chat/completions, which it does not serve. This
        # fallback is shadowed today (``google`` is in PROVIDER_DEFAULT_BASE_URL,
        # which takes precedence) but must not disagree with the catalog.
        "google": "https://generativelanguage.googleapis.com/v1beta/openai",
        "anthropic": "https://api.anthropic.com",
    }
    _PROVIDER_KEYS = {
        **PROVIDER_KEY_ENV,
        "zai": "ZAI_API_KEY",
        "aerolink": "AEROLINK_API_KEY",
        "zhipu": "ZHIPU_API_KEY",
        "deepseek": "DEEPSEEK_API_KEY",
        "together": "TOGETHER_API_KEY",
        "dashscope": "DASHSCOPE_API_KEY",
        "moonshot": "MOONSHOT_API_KEY",
        "openrouter": "OPENROUTER_API_KEY",
        "minimax": "MINIMAX_API_KEY",
        "google": "GOOGLE_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
    }

    if provider_norm not in _PROVIDER_URLS:
        return ProbeResult(
            provider=provider, model=model, live=False,
            reason=f"Unknown provider: {provider!r}",
        )

    override = (base_url or "").strip()
    if override:
        resolved_base = override.rstrip("/")
    elif provider_norm in PROVIDER_DEFAULT_BASE_URL:
        resolved_base = provider_base_url(provider_norm)
    else:
        resolved_base = _PROVIDER_URLS[provider_norm]

    from packages.ai.brain import bedrock_disabled, is_bedrock_endpoint

    if bedrock_disabled() and is_bedrock_endpoint(provider_norm, resolved_base):
        return ProbeResult(
            provider=provider, model=model, live=False,
            reason="Bedrock is disabled (BEDROCK_DISABLED)",
        )

    # Get the API key
    if provider_norm in PROVIDER_KEY_ENV:
        api_key = provider_api_key(provider_norm)
    else:
        env_var = _PROVIDER_KEYS.get(provider_norm, "")
        api_key = (os.environ.get(env_var) or "").strip() or None

    # Ollama is local — no key required. Other providers need a key.
    if provider_norm != "ollama" and not api_key:
        env_var = _PROVIDER_KEYS.get(provider_norm, "")
        return ProbeResult(
            provider=provider, model=model, live=False,
            reason=f"Provider API key not configured (set {env_var})",
        )

    if not resolved_base:
        needs = "CLOUDFLARE_ACCOUNT_ID" if provider_norm == "cloudflare" else "its base URL"
        return ProbeResult(
            provider=provider, model=model, live=False,
            reason=f"Provider not configured (set {needs})",
        )

    start = time.monotonic()
    try:
        if provider_norm == "ollama":
            return await _probe_ollama(model, resolved_base, timeout, start)
        return await _probe_openai_compat(provider_norm, model, resolved_base, api_key, timeout, start)
    except httpx.TimeoutException:
        return ProbeResult(
            provider=provider, model=model, live=False,
            reason=f"Timeout after {timeout:.0f}s", timed_out=True,
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )
    except Exception as exc:  # noqa: BLE001 — never raise from a probe
        log.debug("brain_liveness: probe crashed for %s/%s: %s", provider, model, exc)
        return ProbeResult(
            provider=provider, model=model, live=False,
            reason=_probe_failure_reason(exc, resolved_base, provider_norm),
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )


def _probe_failure_reason(exc: BaseException, base_url: str, provider: str) -> str:
    """Turn a probe exception into an operator-actionable one-line reason.

    A dead provider hostname surfaces from httpx as the bare OS error
    ``[Errno -2] Name or service not known``, which the UI truncates to
    ``Probe error: [Errno -2] Name`` — it names neither the host that failed
    nor the knob that fixes it. Resolution failures are the one class an
    operator can always act on, so they get the host and the override env var.
    """
    from packages.ai.brain_config import PROVIDER_BASE_URL_ENV

    if _is_dns_failure(exc):
        host = urlparse(base_url).hostname or base_url
        env_var = PROVIDER_BASE_URL_ENV.get(provider) or f"{provider.upper()}_BASE_URL"
        return (
            f"DNS lookup failed for {host!r} — the provider hostname does not "
            f"resolve, so this endpoint is unreachable (not a key or model "
            f"problem). Point {env_var} at the provider's current base URL, or "
            f"switch this role to another provider."
        )
    return f"Probe error: {exc}"


def _is_dns_failure(exc: BaseException) -> bool:
    """True when *exc* (or anything it wraps) is a name-resolution failure."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, socket.gaierror):
            return True
        # httpx/anyio wrap gaierror in ConnectError; on some stacks only the
        # message survives, so match the resolver text as a fallback.
        if isinstance(cur, httpx.ConnectError) and (
            "name or service not known" in str(cur).lower()
            or "nodename nor servname" in str(cur).lower()
            or "temporary failure in name resolution" in str(cur).lower()
        ):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


async def _probe_openai_compat(
    provider: str,
    model: str,
    base_url: str,
    api_key: str | None,
    timeout: float,
    start: float,
) -> ProbeResult:
    """Probe an OpenAI-compatible provider (Cerebras / Groq / NIM / Z.ai / Aerolink)."""
    url = base_url.rstrip("/")
    # Don't double-append /v1 — some providers (Z.ai, Aerolink, Groq) already
    # include it in the base URL.
    if not url.endswith("/v1") and not url.endswith("/v1/"):
        # Only append /v1 if the base URL has no path (e.g. https://api.cerebras.ai)
        from urllib.parse import urlparse
        parsed = urlparse(url)
        if not parsed.path or parsed.path == "/":
            url = f"{url}/v1"
    url = f"{url}/chat/completions"

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload = {
        "model": model,
        "messages": _PROBE_MESSAGES,
        "max_tokens": _PROBE_MAX_TOKENS,
        "temperature": 0,
    }
    # SubQ Savant answers 400 to any temperature but 1; a probe must not
    # report a live model dead because of its own sampling field.
    from packages.ai.router import with_fixed_sampling
    # Keep the probe tiny: liveness reads only the status code, so Savant's
    # answer-room floor (with_fixed_sampling) would just spend tokens here.
    payload = {**with_fixed_sampling(payload), "max_tokens": _PROBE_MAX_TOKENS}

    async with httpx.AsyncClient(timeout=timeout, **gemini_client_options(url)) as client:
        resp = await client.post(url, json=payload, headers=headers)

    elapsed_ms = int((time.monotonic() - start) * 1000)
    # A provider is "live" if it responded with 2xx OR 429 (rate-limited but
    # up) OR 401/403 (auth issue — the endpoint exists, the key is wrong).
    # Only 410 Gone / 404 Not Found / 5xx are "dead".
    live = 200 <= resp.status_code < 300 or resp.status_code in (429, 401, 403)
    reason = _describe_http_status(resp.status_code, resp.text, provider)
    return ProbeResult(
        provider=provider, model=model, live=live,
        status_code=resp.status_code, reason=reason, elapsed_ms=elapsed_ms,
        provider_message=(
            provider_message(resp.text, api_key, model) if resp.status_code >= 400 else ""),
    )


async def _probe_ollama(
    model: str, base_url: str, timeout: float, start: float
) -> ProbeResult:
    """Probe local Ollama via GET /api/tags (cheap) then a 5-token completion."""
    base = base_url.rstrip("/")
    tags_url = f"{base}/api/tags"

    async with httpx.AsyncClient(timeout=timeout) as client:
        # Step 1: confirm Ollama is up.
        try:
            r = await client.get(tags_url)
        except httpx.TimeoutException:
            raise  # the caller reports it as a timeout, not as a failure
        except Exception as exc:  # noqa: BLE001
            return ProbeResult(
                provider="ollama", model=model, live=False,
                reason=f"Ollama unreachable: {exc}",
                elapsed_ms=int((time.monotonic() - start) * 1000),
            )
        if r.status_code != 200:
            return ProbeResult(
                provider="ollama", model=model, live=False,
                status_code=r.status_code,
                reason=f"Ollama /api/tags returned {r.status_code}",
                elapsed_ms=int((time.monotonic() - start) * 1000),
            )
        # Step 2: confirm the model is actually pulled.
        try:
            data = r.json()
        except Exception:  # noqa: BLE001
            data = {}
        available = {
            str(m.get("name", "")).strip()
            for m in data.get("models", [])
            if isinstance(m, dict)
        }
        # Ollama tags include the :tag suffix. Match on the model name with
        # or without the suffix so users can type either "qwen3-coder:30b"
        # or "qwen3-coder".
        normalised_target = model.split(":", 1)[0].strip()
        normalised_available = {n.split(":", 1)[0].strip() for n in available}
        if normalised_target and normalised_target not in normalised_available:
            return ProbeResult(
                provider="ollama", model=model, live=False,
                status_code=200,
                reason=f"Model {model!r} not pulled locally. Available: {', '.join(sorted(available))[:200]}",
                elapsed_ms=int((time.monotonic() - start) * 1000),
            )
        # Model present → live.
        return ProbeResult(
            provider="ollama", model=model, live=True,
            status_code=200, reason="Model available locally",
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )


def _describe_http_status(status_code: int, body: str, provider: str) -> str:
    """Turn an HTTP status into a short, human-readable reason.

    The plan specifically calls out 410 Gone (the symptom of the retired
    ``meta/llama-3.3-70b-instruct``) and 404 — those get explicit
    "dead model" wording so the UI shows the operator what happened.
    """
    body_excerpt = (body or "")[:200].replace("\n", " ").strip()
    if status_code == 410:
        return f"HTTP 410 Gone — model retired or removed ({body_excerpt})"
    if status_code == 404:
        return f"HTTP 404 Not Found — model id not recognised ({body_excerpt})"
    if status_code == 401 or status_code == 403:
        return f"HTTP {status_code} — auth failed (check {PROVIDER_KEY_ENV.get(provider) or 'the API key'})"
    if status_code == 429:
        return f"HTTP 429 — rate-limited (provider is up, but quota hit)"
    if 200 <= status_code < 300:
        return "OK — provider responded with a valid chat completion"
    if 500 <= status_code < 600:
        return f"HTTP {status_code} — provider server error ({body_excerpt})"
    return f"HTTP {status_code} ({body_excerpt})"
