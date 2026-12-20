"""services/sandbox_providers.py — Registry of sandbox providers and failover.

:class:`services.e2b_sandbox.E2BSandboxSession` runs every agent tool call
through six calls on its sandbox object, the E2B ``AsyncSandbox`` surface:

* ``await commands.run(cmd, timeout=..., background=False)`` → object with
  ``stdout``, ``stderr``, ``exit_code`` (a non-zero exit may be returned or
  raised with an ``exit_code`` attribute; the session handles both)
* ``await files.write(path, str | bytes)`` / ``await files.read(path) -> str``
  (a missing file raises ``FileNotFoundError``)
* ``await set_timeout(seconds)`` — keepalive
* ``get_host(port) -> str`` (sync or async) — public host for a preview
* ``await kill()``

A provider is an async *opener* ``(E2BConfig) -> sandbox`` returning an object
with that surface. To add one:

1. write ``services/<name>_sandbox.py`` with the opener,
2. add its name to ``SANDBOX_PROVIDERS`` in :mod:`services.e2b_config`
   (it then reads ``<NAME>_API_KEY``, ``<NAME>_SNAPSHOT``, ``<NAME>_API_URL``),
3. register the opener in ``_BUILTIN`` below.

``SANDBOX_PROVIDER`` takes an ordered list (``hoody,freestyle,daytona,instabox,e2b``):
:func:`open_first_available` tries each provider in turn and returns the
first sandbox that opens, so a provider out of quota fails over to the next.
"""
from __future__ import annotations

import asyncio
import importlib
import logging
import time
from typing import Any, Awaitable, Callable

from services.e2b_config import _SDK_MODULE
from services.e2b_config import (
    PROVIDER_DAYTONA,
    PROVIDER_E2B,
    PROVIDER_FREESTYLE,
    PROVIDER_HOODY,
    PROVIDER_INSTABOX,
    E2BConfig,
)

log = logging.getLogger("qwen-proxy")

Opener = Callable[[E2BConfig], Awaitable[Any]]


async def _open_e2b(config: E2BConfig) -> Any:
    """Create an E2B ``AsyncSandbox`` (needs ``e2b-code-interpreter``)."""
    from e2b_code_interpreter import AsyncSandbox

    return await AsyncSandbox.create(
        api_key=config.api_key,
        timeout=config.timeout_sec,
        **({"template": config.template} if config.template else {}),
        **({"metadata": config.metadata} if config.metadata else {}),
    )


async def _open_freestyle(config: E2BConfig) -> Any:
    from services import freestyle_sandbox

    return await freestyle_sandbox.open_freestyle_sandbox(config)


async def _open_daytona(config: E2BConfig) -> Any:
    from services import daytona_sandbox

    return await daytona_sandbox.open_daytona_sandbox(config)


async def _open_instabox(config: E2BConfig) -> Any:
    from services import instabox_sandbox

    return await instabox_sandbox.open_instabox_sandbox(config)


async def _open_hoody(config: E2BConfig) -> Any:
    from services import hoody_sandbox

    return await hoody_sandbox.open_hoody_sandbox(config)


_BUILTIN: dict[str, Opener] = {
    PROVIDER_E2B: _open_e2b,
    PROVIDER_FREESTYLE: _open_freestyle,
    PROVIDER_DAYTONA: _open_daytona,
    PROVIDER_INSTABOX: _open_instabox,
    PROVIDER_HOODY: _open_hoody,
}
_openers: dict[str, Opener] = dict(_BUILTIN)


def register_sandbox_provider(name: str, opener: Opener) -> None:
    """Register (or replace) the opener for provider *name*."""
    _openers[name.strip().lower()] = opener


def get_opener(name: str) -> Opener | None:
    return _openers.get(name)


# The names each opener imports from its SDK. Some SDKs (daytona) are lazy packages: the
# top-level import is cheap and the heavy submodules load on first attribute access, so
# warming only the package leaves the real import to the opener, on the event loop.
_SDK_NAMES: dict[str, tuple[str, ...]] = {
    PROVIDER_E2B: ("AsyncSandbox",),
    PROVIDER_DAYTONA: ("AsyncDaytona", "CreateSandboxFromSnapshotParams", "DaytonaConfig"),
    PROVIDER_INSTABOX: ("Client", "NotFoundError"),
    PROVIDER_HOODY: ("connect",),
}


def _import_sdk(provider: str) -> None:
    module = importlib.import_module(_SDK_MODULE.get(provider, provider))
    for name in _SDK_NAMES.get(provider, ()):
        getattr(module, name)


async def _warm_sdk(provider: str) -> None:
    """Import *provider*'s SDK, and the names its opener uses, in a worker thread.

    The first Daytona SDK import builds hundreds of pydantic models and held the event
    loop for ~10 s on Render's free instance, failing the health check. A missing SDK or
    name is left for the opener to report.
    """
    try:
        await asyncio.to_thread(_import_sdk, provider)
    except (ImportError, AttributeError):
        pass


# A provider that refused for quota or credit is moved to the back of the chain
# for this long. Production 2026-12-05: every task re-asked Freestyle (vCPU
# allowance), Instabox (100 starts/day) and E2B (credit_exhausted) before
# giving up, adding three refused round-trips to each sandbox open.
_QUOTA_COOLDOWN_SEC = 900.0
_QUOTA_SIGNALS = (
    "429", "rate_limit", "rate limited", "limit_exceeded", "limit reached",
    "credit", "quota", "allowance", "blocked",
)
_cooling_until: dict[str, float] = {}


def _is_quota_refusal(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(signal in text for signal in _QUOTA_SIGNALS)


def _cooling_last(configs: list[E2BConfig]) -> list[E2BConfig]:
    """*configs* with quota-cooling providers moved last; never drops one."""
    now = time.monotonic()
    ready = [c for c in configs if _cooling_until.get(c.provider, 0.0) <= now]
    return ready + [c for c in configs if c not in ready]


async def open_first_available(configs: list[E2BConfig]) -> tuple[Any, E2BConfig]:
    """Open a sandbox with the first provider in *configs* that succeeds.

    Providers that recently refused for quota are tried last rather than
    skipped, so a provider whose allowance reset early still serves.
    Raises ``RuntimeError`` naming every provider's failure when none opens.
    """
    failures: list[str] = []
    for config in _cooling_last(configs):
        opener = get_opener(config.provider)
        if opener is None:
            failures.append(f"{config.provider}: no opener registered")
            continue
        try:
            await _warm_sdk(config.provider)
            sandbox = await opener(config)
        except Exception as exc:  # noqa: BLE001 - one provider down must not stop the chain
            log.warning("Sandbox provider %s failed to open; trying the next: %s", config.provider, exc)
            failures.append(f"{config.provider}: {exc}")
            if _is_quota_refusal(exc):
                _cooling_until[config.provider] = time.monotonic() + _QUOTA_COOLDOWN_SEC
            continue
        _cooling_until.pop(config.provider, None)
        return sandbox, config
    raise RuntimeError("; ".join(failures) or "no sandbox provider configured")
