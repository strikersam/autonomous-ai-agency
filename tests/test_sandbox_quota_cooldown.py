"""A sandbox provider that refused for quota is tried last, not first (2026-12-05)."""
from __future__ import annotations

import pytest

from services import sandbox_providers as sp
from services.e2b_config import E2BConfig


def _cfg(provider: str) -> E2BConfig:
    return E2BConfig(api_key="k", provider=provider)


async def test_quota_refusal_moves_provider_last_and_success_clears_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tried: list[str] = []
    refusing = {"freestyle": "Freestyle API 429 LIMIT_EXCEEDED", "e2b": "403: team is blocked: credit_exhausted"}

    async def opener(config: E2BConfig) -> str:
        tried.append(config.provider)
        if config.provider in refusing:
            raise RuntimeError(refusing[config.provider])
        return f"box:{config.provider}"

    async def no_warm(provider: str) -> None:
        return None

    monkeypatch.setattr(sp, "_openers", {p: opener for p in ("freestyle", "e2b", "instabox")})
    monkeypatch.setattr(sp, "_warm_sdk", no_warm)
    chain = [_cfg("freestyle"), _cfg("e2b"), _cfg("instabox")]

    box, used = await sp.open_first_available(chain)
    assert (box, used.provider) == ("box:instabox", "instabox")
    assert tried == ["freestyle", "e2b", "instabox"]

    tried.clear()
    await sp.open_first_available(chain)
    assert tried == ["instabox"], "quota-refused providers wait at the back"

    refusing.clear()
    tried.clear()
    _, used = await sp.open_first_available([_cfg("freestyle"), _cfg("e2b")])
    assert used.provider == "freestyle", "a cooling provider is still tried, never dropped"
    assert "freestyle" not in sp._cooling_until


async def test_a_non_quota_failure_does_not_cool(monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(config: E2BConfig) -> str:
        raise RuntimeError("connection reset")

    async def no_warm(provider: str) -> None:
        return None

    monkeypatch.setattr(sp, "_openers", {"daytona": down})
    monkeypatch.setattr(sp, "_warm_sdk", no_warm)
    with pytest.raises(RuntimeError):
        await sp.open_first_available([_cfg("daytona")])
    assert sp._cooling_until == {}
