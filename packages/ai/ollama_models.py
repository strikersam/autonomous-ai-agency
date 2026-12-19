"""Keep Ollama requests on models that are actually installed.

The Ollama presets (``config/models.yaml``, ``packages/ai/brain_config.py``)
and the router's built-in defaults name models such as ``deepseek-r1:32b`` or
``qwen3-coder:30b``. When the operator has not pulled those, every call 404s
and the local brain looks dead even though Ollama is serving other models.

:func:`reconcile_with_installed` filters a provider's candidate list down to
installed models and, when none of them is installed, substitutes the largest
installed chat model. The ``/api/tags`` lookup is cached briefly; when it
fails the candidates pass through unchanged (the pre-existing behaviour).
"""
from __future__ import annotations

import logging
import time
from collections.abc import Collection

import httpx

log = logging.getLogger("qwen-proxy")

_TAGS_TTL_SECONDS = 60.0
# Tests switch the live lookup off (tests/conftest.py) so no test reaches a real
# Ollama on the developer's machine; tests of this module switch it back on.
lookup_enabled = True
_tags_cache: dict[str, tuple[float, list[tuple[str, int]]]] = {}

# Embedding models answer /api/tags but cannot serve chat completions.
_NON_CHAT_MARKERS = ("embed", "bge-", "nomic-bert", "rerank")


async def installed_models(base_url: str) -> list[tuple[str, int]] | None:
    """Return ``[(name, size_bytes), ...]`` from ``GET /api/tags``, or ``None`` on failure."""
    base = base_url.rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    cached = _tags_cache.get(base)
    if cached and time.monotonic() - cached[0] < _TAGS_TTL_SECONDS:
        return cached[1]
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
            resp = await client.get(f"{base}/api/tags")
        resp.raise_for_status()
        models = [
            (str(m.get("name") or m.get("model") or ""), int(m.get("size") or 0))
            for m in (resp.json().get("models") or [])
        ]
    except Exception as exc:  # noqa: BLE001 - lookup is advisory, never fatal
        log.debug("ollama_models: /api/tags unreachable at %s: %s", base, exc)
        return None
    models = [(name, size) for name, size in models if name]
    _tags_cache[base] = (time.monotonic(), models)
    return models


def _is_installed(model: str, names: set[str]) -> bool:
    return model in names or (":" not in model and f"{model}:latest" in names)


def _best_chat_model(installed: list[tuple[str, int]]) -> str | None:
    chat = [
        (name, size) for name, size in installed
        if not any(marker in name.lower() for marker in _NON_CHAT_MARKERS)
    ]
    if not chat:
        return None
    return max(chat, key=lambda item: item[1])[0]


def pick_installed(
    candidates: list[str], installed: list[tuple[str, int]],
    keep: Collection[str] = (),
) -> list[str]:
    """Pure core of :func:`reconcile_with_installed` (kept sync for tests).

    *keep* names candidates that stay even when they are not installed.
    """
    names = {name for name, _ in installed}
    kept = [m for m in candidates if m in keep or _is_installed(m, names)]
    if kept:
        return kept
    best = _best_chat_model(installed)
    if best is None:
        return candidates
    log.warning(
        "ollama_models: none of %s is installed in Ollama; using installed model %s instead",
        candidates, best,
    )
    return [best]


def lists_installed_models(provider_type: str, provider_id: str) -> bool:
    """Whether *provider* is an Ollama server whose ``/api/tags`` is worth reading.

    True for an Ollama record, and for the operator's self-hosted brain: the home
    PC is registered as an openai-compatible record (its tunnel URL ends in
    ``/v1``), so without this its calls tried preset models it never pulled, a
    404 round trip each, before its own default. Never raises; a self-hosted
    server that is not Ollama just fails the lookup and keeps its candidates.
    """
    if provider_type == "ollama":
        return True
    try:
        from services.operator_brain_provider import operator_local_brain

        operator = operator_local_brain()
    except Exception:  # noqa: BLE001 - the check is advisory, never fatal
        return False
    return bool(operator and operator.get("provider_id") == provider_id)


def proxy_aliases(provider_type: str, candidates: list[str]) -> set[str]:
    """Candidates that may be proxy aliases, which ``/api/tags`` never lists.

    The operator's brain is our own proxy (an openai-compatible record), which
    resolves ``MODEL_MAP`` aliases such as ``coding`` - whether requested, the
    record's default, or a fallback. Aliases carry no ``:tag``, while the Ollama
    preset names this module filters out all do. Plain Ollama has no alias map,
    so there nothing is kept.
    """
    if provider_type == "ollama":
        return set()
    return {m for m in candidates if m and ":" not in m}


async def reconcile_with_installed(
    base_url: str, candidates: list[str], keep: Collection[str] = (),
) -> list[str]:
    """Restrict *candidates* to installed Ollama models (plus *keep*); unchanged if Ollama can't be listed."""
    if not lookup_enabled:
        return candidates
    installed = await installed_models(base_url)
    if not installed:
        return candidates
    return pick_installed(candidates, installed, keep)


def clear_cache() -> None:
    """Drop the cached ``/api/tags`` results (tests, or after a pull)."""
    _tags_cache.clear()
