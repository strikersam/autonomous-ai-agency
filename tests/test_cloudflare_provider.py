"""tests/test_cloudflare_provider.py — Cloudflare Workers AI as a free provider.

The free Workers plan serves some models only, stops at 10,000 neurons a day (429, code
3036) until 00:00 UTC, and answers with 256 tokens when a request names no cap
(developers.cloudflare.com/workers-ai, read 2026-12-23).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import services.brain_failover as bf
from packages.ai import brain_config as bc
from packages.ai import inference_policy as policy
from packages.llm import quarantine

ACCOUNT = "0123456789abcdef0123456789abcdef"
URL = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/ai/v1"
DEFAULT = "@cf/openai/gpt-oss-120b"
MODELS = [DEFAULT, "@cf/zai-org/glm-4.7-flash", "@cf/google/gemma-4-26b-a4b-it"]
NEEDS_PAID_PLAN = ("@cf/zai-org/glm-5.3", "@cf/moonshotai/kimi-k2.6")
DAILY_LIMIT = json.dumps({"success": False, "errors": [{"code": 3036, "message": (
    "You have used up your daily free allocation of 10,000 neurons. Please upgrade to "
    "Cloudflare's Workers Paid plan if you would like to continue usage.")}]})


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "test-token")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", ACCOUNT)
    monkeypatch.delenv("CLOUDFLARE_BASE_URL", raising=False)
    monkeypatch.delenv("CLOUDFLARE_MODEL", raising=False)
    monkeypatch.setenv("PROVIDER_PRIVACY_MODE", "local_first_free_cloud")


def test_every_list_names_the_same_free_models():
    spec = next(s for s in bf._PROVIDER_REGISTRY if s["id"] == "cloudflare")
    assert spec["models"] == bc.PROVIDER_CANDIDATES["cloudflare"] == MODELS
    assert policy.free_models("cloudflare") == MODELS
    from packages.llm.config import load_config

    assert [m.id for m in load_config().models_for("cloudflare")] == MODELS
    assert set(bc.PROVIDER_PRESETS["cloudflare"].values()) == {DEFAULT}
    assert "cloudflare" not in bc.RECOMMENDED_PROVIDER_PRIORITY


def test_it_joins_the_free_chain_at_the_accounts_url():
    info = bf.BrainFailoverManager().get_provider("cloudflare")
    assert (info.base_url, info.tier, info.default_model) == (URL, "free", DEFAULT)


@pytest.mark.parametrize("account", ["", "short", "../../../zones/0123456789abcdef0"])
def test_without_a_valid_account_id_it_is_not_configured(monkeypatch, account):
    from packages.ai.router import ProviderRouter
    from packages.llm.config import load_config

    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", account)
    assert bc.provider_base_url("cloudflare") == ""
    assert bf.BrainFailoverManager().get_provider("cloudflare") is None
    assert not load_config().providers["cloudflare"].enabled
    assert "cloudflare-ai" not in {p.provider_id for p in ProviderRouter.from_env().providers}


def test_the_gateway_and_main_router_use_the_same_url():
    from packages.ai.router import ProviderRouter
    from packages.llm.config import load_config

    assert load_config().providers["cloudflare"].base_url == URL
    record = next(p for p in ProviderRouter.from_env().providers if p.provider_id == "cloudflare-ai")
    assert (record.base_url, record.default_model) == (URL, DEFAULT)


@pytest.mark.parametrize("pid", ["cloudflare", "cloudflare-ai"])
def test_only_free_plan_models_pass_the_free_mode(monkeypatch, pid):
    assert all(policy.permits(pid, URL, m) for m in MODELS)
    assert not any(policy.permits(pid, URL, m) for m in NEEDS_PAID_PLAN)
    monkeypatch.setenv("PROVIDER_PRIVACY_MODE", "local_only")
    assert not policy.permits(pid, URL, DEFAULT)


def test_the_daily_limit_rests_the_provider_until_the_reset(monkeypatch):
    rested: dict[str, float] = {}
    monkeypatch.setattr(bf, "quarantine_provider", lambda pid, why, ttl: rested.update({pid: ttl}))
    monkeypatch.setattr(quarantine, "quarantine_seconds", lambda: 24 * 3600.0)
    monkeypatch.setattr(quarantine, "seconds_to_utc_midnight", lambda: 5000.0)
    assert quarantine.is_funds_refusal(429, DAILY_LIMIT)
    quarantine.quarantine_provider("cloudflare", "429 out of credit/quota")
    quarantine.quarantine_provider("mistral", "429 out of credit/quota")
    assert rested == {"cloudflare": 5060.0, "mistral": 86400.0}


def test_the_reset_is_the_next_midnight_utc():
    now = datetime.now(timezone.utc)
    reset = now + timedelta(seconds=quarantine.seconds_to_utc_midnight())
    assert (reset + timedelta(seconds=5)).date() == now.date() + timedelta(days=1)
    assert (reset + timedelta(seconds=5)).hour == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("body,rests", [
    (DAILY_LIMIT, True),
    ('{"errors": [{"code": 3040, "message": "Capacity temporarily exceeded."}]}', False),
])
async def test_the_main_router_rests_it_for_the_day_too(monkeypatch, body, rests):
    """It used the ordinary 20 s backoff and ignored a rest set by the other paths."""
    from packages.ai import router as rt

    await rt.clear_cooldowns()
    off: dict[str, str] = {}
    calls: list[str] = []
    monkeypatch.setattr(bf, "disabled_providers", lambda force=False: off)
    monkeypatch.setattr(bf, "quarantine_provider", lambda pid, why, ttl: off.update({pid: why}))

    async def refuse(self, *args, **kwargs):
        calls.append("cloudflare-ai")
        return httpx.Response(429, text=body, request=httpx.Request("POST", URL))

    monkeypatch.setattr(rt.ProviderRouter, "_post_chat", refuse)
    # The real watchdog would answer these refusals by saving a switch to another brain.
    monkeypatch.setattr(rt, "_notify_watchdog", lambda *args, **kwargs: None)
    router = rt.ProviderRouter([rt.ProviderConfig(
        provider_id="cloudflare-ai", type="openai-compatible", base_url=URL,
        api_key="test-token", default_model=DEFAULT)])
    payload = {"messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(rt.ProviderFallbackError):
        await router.chat_completion(payload)
    assert calls == ["cloudflare-ai"]
    assert ("cloudflare" in off) is rests

    monkeypatch.setattr(rt, "is_provider_on_cooldown", _never)
    with pytest.raises(Exception):
        await router.chat_completion(payload)
    assert len(calls) == (1 if rests else 2)


async def _never(_provider_id: str) -> bool:
    return False


@pytest.mark.asyncio
async def test_a_token_alone_is_reported_as_not_configured(monkeypatch):
    from backend.doctor_live import _probe_one
    from backend.provider_keys import spec_key_present
    from services.brain_liveness import probe_model_liveness

    spec = next(s for s in bf._PROVIDER_REGISTRY if s["id"] == "cloudflare")
    assert spec_key_present(spec)
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID")
    assert not bc.provider_key_present("cloudflare")
    assert not spec_key_present(spec)
    report = await _probe_one(spec, {}, spec_key_present(spec), None, None)
    assert report.verdict == "not_configured" and "CLOUDFLARE_ACCOUNT_ID" in report.detail
    assert "CLOUDFLARE_ACCOUNT_ID" in (await probe_model_liveness("cloudflare", DEFAULT)).reason


def test_busy_and_paid_plan_refusals_are_not_the_daily_limit():
    busy = json.dumps({"errors": [{"code": 3040, "message":
                                   "Capacity temporarily exceeded, please try again."}]})
    paid = json.dumps({"errors": [{"code": 5035, "message":
                                   "This model requires a Workers Paid plan."}]})
    assert not quarantine.is_funds_refusal(429, busy)
    assert quarantine.is_model_not_allowed(403, paid)
    assert not quarantine.is_model_not_allowed(403, json.dumps(
        {"errors": [{"code": 3023, "message": "Service unavailable for account"}]}))


def test_an_output_cap_is_sent_only_when_the_caller_set_none():
    from packages.ai.router import with_cloudflare_output_cap

    assert with_cloudflare_output_cap({"model": DEFAULT})["max_tokens"] == 8192
    for untouched in ({"model": DEFAULT, "max_tokens": 50}, {"model": "gpt-oss-120b"}):
        assert with_cloudflare_output_cap(untouched) is untouched


@pytest.mark.asyncio
async def test_a_failover_call_reaches_workers_ai(monkeypatch):
    from packages.ai import failover_client as fc

    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    class Client(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(transport=httpx.MockTransport(answer))

    manager = bf.BrainFailoverManager()
    info = manager.get_provider("cloudflare")
    monkeypatch.setattr(manager, "next_provider", lambda exclude=(), **_: (
        None if "cloudflare" in (exclude or ()) else info))
    monkeypatch.setattr(bf, "get_failover_manager", lambda: manager)
    monkeypatch.setattr(fc.httpx, "AsyncClient", Client)
    monkeypatch.setattr(fc, "_router_enabled", lambda: False)
    result = await fc.failover_chat_completion(
        {"messages": [{"role": "user", "content": "hi"}]})
    assert (result.text, result.provider_id, result.model) == ("ok", "cloudflare", DEFAULT)
    assert str(sent[0].url) == f"{URL}/chat/completions"
    assert json.loads(sent[0].content)["max_tokens"] > 256
