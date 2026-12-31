"""tests/test_inference_policy.py — PROVIDER_PRIVACY_MODE: local first, free second, paid by choice.

Proves at the classifier, at ``ProviderRouter`` (no HTTP request reaches a blocked
provider) and at the gateway candidate builder that:
  * local_only never selects a remote or paid provider;
  * local_first_free_cloud never selects paid, promotional or unknown billing;
  * an invalid mode fails closed to local_only;
  * the default is local_first_free_cloud.
"""
from __future__ import annotations

import httpx
import pytest

from packages.ai import inference_policy as ip
from packages.ai.router import (InferencePolicyBlockedError, ProviderConfig,
                                ProviderRouter, clear_cooldowns)
from packages.config import inference_settings as cfg

LOCAL = ProviderConfig(provider_id="ollama", type="ollama", base_url="http://127.0.0.1:11434",
                       default_model="qwen3.6:35b-a3b")
GROQ = ProviderConfig(provider_id="groq", type="openai", base_url="https://api.groq.com/openai/v1",
                      api_key="test-key", default_model="llama")
ANTHROPIC = ProviderConfig(provider_id="anthropic", type="openai", base_url="https://api.anthropic.com",
                           api_key="test-key", default_model="claude")
CEREBRAS = ProviderConfig(provider_id="cerebras", type="openai", base_url="https://api.cerebras.ai/v1",
                          api_key="test-key", default_model="gpt-oss")
TUNNEL = ProviderConfig(provider_id="home-pc", type="openai",
                        base_url="https://example.ngrok-free.dev/v1", api_key="test-key")
MYSTERY = ProviderConfig(provider_id="brand-new", type="openai", base_url="https://api.example.com/v1",
                         api_key="test-key")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    ip.reset_cache()
    yield
    ip.reset_cache()


def _mode(monkeypatch, mode: str | None) -> None:
    if mode is None:
        monkeypatch.delenv("PROVIDER_PRIVACY_MODE", raising=False)
    else:
        monkeypatch.setenv("PROVIDER_PRIVACY_MODE", mode)


# ── classification ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("host,local", [
    ("localhost", True), ("127.0.0.1", True), ("::1", True), ("10.0.0.5", True),
    ("192.168.1.20", True), ("host.docker.internal", True), ("ollama", True),
    ("gpu-box.local", True), ("api.groq.com", False), ("example.ngrok-free.dev", False),
    ("8.8.8.8", False), ("", False),
    # A bare number is an IPv4 address to a resolver (134744072 is 8.8.8.8), not a LAN name.
    ("134744072", False), ("0x8080808", False), ("2130706433", False),
])
def test_locality_is_decided_by_the_host(host, local):
    assert ip.is_local_host(host) is local


def test_billing_comes_from_the_registry_and_aliases():
    assert ip.classify("groq", GROQ.base_url).billing == ip.CLOUD_FREE_TIER
    assert ip.classify("nvidia-nim", "https://integrate.api.nvidia.com/v1").billing == ip.CLOUD_FREE_TIER
    assert ip.classify("cerebras", CEREBRAS.base_url).billing == ip.PROMOTIONAL_CREDIT
    assert ip.classify("anthropic", ANTHROPIC.base_url).billing == ip.PAID
    assert ip.classify("litellm", "http://localhost:4000").billing == ip.UNKNOWN_BILLING


def test_unregistered_provider_is_classified_by_endpoint():
    assert ip.classify("brand-new", MYSTERY.base_url).billing == ip.UNKNOWN_BILLING
    assert ip.classify("my-box", "http://192.168.1.9:8080/v1").billing == ip.LOCAL_FREE


def test_openrouter_is_billed_per_model():
    url = "https://openrouter.ai/api/v1"
    assert ip.classify("openrouter", url, "qwen/qwen3-coder:free").billing == ip.CLOUD_FREE_TIER
    assert ip.classify("openrouter", url, "anthropic/claude-opus").billing == ip.PAID


def test_local_registry_id_on_a_remote_host_is_not_local():
    c = ip.classify("ollama", "https://example.ngrok-free.dev")
    assert c.billing == ip.LOCAL_FREE and c.local is False


# ── modes ───────────────────────────────────────────────────────────────────────

def test_default_mode_is_local_first_free_cloud(monkeypatch):
    """Unset must not refuse every call on a cloud deploy that has no local model."""
    _mode(monkeypatch, None)
    assert cfg.privacy_mode() == cfg.LOCAL_FIRST_FREE_CLOUD


def test_default_mode_keeps_free_cloud_and_refuses_paid(monkeypatch):
    _mode(monkeypatch, None)
    allowed, blocked = ip.filter_providers([GROQ, ANTHROPIC, LOCAL])
    assert allowed == [LOCAL, GROQ]
    assert [pid for pid, _ in blocked] == [ANTHROPIC.provider_id]


def test_default_mode_allows_the_operator_pc_behind_a_tunnel(monkeypatch):
    _mode(monkeypatch, None)
    assert ip.permits("ollama", "https://example.ngrok-free.dev", "qwen4:35b-a3b-q4_K_M")


def test_control_catalogue_default_matches_the_code_default():
    from packages.config.control_catalogue import CONTROLS
    spec = next(c for c in CONTROLS if c.key == "PROVIDER_PRIVACY_MODE")
    assert spec.default == cfg.DEFAULT_PRIVACY_MODE


@pytest.mark.parametrize("raw", ["paid", "LOCAL", "yes", "explicit"])
def test_invalid_mode_fails_closed(monkeypatch, raw):
    _mode(monkeypatch, raw)
    assert cfg.privacy_mode() == cfg.LOCAL_ONLY
    assert cfg.privacy_mode_is_valid() is False
    allowed, _ = ip.filter_providers([GROQ, ANTHROPIC, LOCAL])
    assert allowed == [LOCAL]


def test_local_only_blocks_every_remote_provider(monkeypatch):
    _mode(monkeypatch, "local_only")
    allowed, blocked = ip.filter_providers([GROQ, ANTHROPIC, CEREBRAS, TUNNEL, MYSTERY, LOCAL])
    assert allowed == [LOCAL]
    assert {pid for pid, _ in blocked} == {"groq", "anthropic", "cerebras", "home-pc", "brand-new"}


def test_free_cloud_mode_allows_only_verified_free_and_puts_local_first(monkeypatch):
    _mode(monkeypatch, "local_first_free_cloud")
    allowed, blocked = ip.filter_providers([GROQ, ANTHROPIC, CEREBRAS, MYSTERY, LOCAL])
    assert allowed == [LOCAL, GROQ]
    assert {pid for pid, _ in blocked} == {"anthropic", "cerebras", "brand-new"}


def test_explicit_paid_filters_nothing(monkeypatch):
    _mode(monkeypatch, "explicit_paid")
    providers = [ANTHROPIC, GROQ, LOCAL]
    assert ip.filter_providers(providers) == (providers, [])


def test_unreadable_billing_file_treats_remote_as_unknown(monkeypatch, tmp_path):
    monkeypatch.setattr(ip, "_BILLING_FILE", tmp_path / "missing.yaml")
    ip.reset_cache()
    _mode(monkeypatch, "local_first_free_cloud")
    allowed, _ = ip.filter_providers([GROQ, LOCAL])
    assert allowed == [LOCAL]  # groq can no longer be shown to be free


def test_unreadable_billing_file_does_not_make_a_local_proxy_free(monkeypatch, tmp_path):
    """A LiteLLM proxy on localhost can forward to paid clouds: never local_free by default."""
    monkeypatch.setattr(ip, "_BILLING_FILE", tmp_path / "missing.yaml")
    ip.reset_cache()
    _mode(monkeypatch, "local_only")
    assert not ip.permits("litellm", "http://localhost:4000", "gpt-4o")
    assert not ip.permits("my-proxy", "http://127.0.0.1:8080", "x")
    assert ip.permits("ollama", "http://127.0.0.1:11434", "qwen3:8b")  # a known daemon still is
    ip.reset_cache()


@pytest.mark.parametrize("pid,url", [
    ("ollama-local", "http://localhost:11434"),
    ("ollama-windows-server", "http://192.168.1.50:11434"),
    ("llama-server", "http://127.0.0.1:8080"),
    ("colibri", "http://127.0.0.1:8090"),
])
def test_unreadable_billing_file_keeps_every_shipped_local_daemon(monkeypatch, tmp_path, pid, url):
    """The ids the routers create and billing.yaml lists as local stay usable under local_only."""
    monkeypatch.setattr(ip, "_BILLING_FILE", tmp_path / "missing.yaml")
    ip.reset_cache()
    _mode(monkeypatch, "local_only")
    try:
        assert ip.permits(pid, url, "qwen3:8b")
        assert not ip.permits(pid, url, "gpt-oss:120b-cloud")  # the hosted-model check stays
    finally:
        ip.reset_cache()


@pytest.mark.parametrize("pid", ["ollama-local", "ollama-windows-server"])
@pytest.mark.parametrize("readable", [True, False])
def test_a_router_ollama_on_a_remote_host_is_never_free(monkeypatch, tmp_path, pid, readable):
    """No billing row for these ids: judged by host, and an unreadable file is not looser."""
    if not readable:
        monkeypatch.setattr(ip, "_BILLING_FILE", tmp_path / "missing.yaml")
    ip.reset_cache()
    _mode(monkeypatch, "local_first_free_cloud")
    try:
        assert not ip.permits(pid, "https://remote.example.com", "qwen3:8b")
        assert ip.permits(pid, "http://192.168.1.50:11434", "qwen3:8b")
    finally:
        ip.reset_cache()


@pytest.mark.parametrize("model", ["gpt-oss:120b-cloud", "deepseek-v3.1:671b-cloud", "qwen3-coder:cloud"])
def test_an_ollama_cloud_model_is_not_local_inference(monkeypatch, model):
    """Ollama runs these on ollama.com through the local daemon: the prompt leaves the host."""
    _mode(monkeypatch, "local_only")
    assert not ip.permits("ollama", "http://127.0.0.1:11434", model)
    _mode(monkeypatch, "local_first_free_cloud")
    assert not ip.permits("ollama", "http://127.0.0.1:11434", model)
    assert ip.permits("ollama", "http://127.0.0.1:11434", "qwen3:8b")


# ── ProviderRouter: blocked providers are never contacted ───────────────────────

def _router(providers, seen: list[str]) -> ProviderRouter:
    """A router whose only network exit records the host it would have contacted."""
    router = ProviderRouter(providers, keep_order=True)

    async def fake_post(provider, payload, timeout_sec=300.0):
        seen.append(httpx.URL(provider.base_url).host)
        return httpx.Response(200, json={"model": "m", "choices": [
            {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]})

    router._post_chat = fake_post  # type: ignore[method-assign]
    return router


@pytest.mark.asyncio
async def test_router_never_calls_a_paid_or_remote_provider_in_local_only(monkeypatch):
    _mode(monkeypatch, "local_only")
    await clear_cooldowns()
    seen: list[str] = []
    router = _router([ANTHROPIC, GROQ, LOCAL], seen)
    result = await router.chat_completion({"model": "", "messages": [{"role": "user", "content": "hi"}]})
    assert result.provider.provider_id == "ollama"
    assert seen and set(seen) == {"127.0.0.1"}


@pytest.mark.asyncio
async def test_router_raises_without_calling_when_nothing_is_allowed(monkeypatch):
    _mode(monkeypatch, "local_only")
    seen: list[str] = []
    router = _router([ANTHROPIC, GROQ], seen)
    with pytest.raises(InferencePolicyBlockedError) as info:
        await router.chat_completion({"model": "x", "messages": [{"role": "user", "content": "hi"}]})
    assert seen == []
    assert info.value.mode == "local_only"
    assert {pid for pid, _ in info.value.blocked} == {"anthropic", "groq"}


@pytest.mark.asyncio
async def test_router_never_selects_paid_in_free_cloud_mode(monkeypatch):
    _mode(monkeypatch, "local_first_free_cloud")
    await clear_cooldowns()
    seen: list[str] = []
    router = _router([ANTHROPIC, CEREBRAS, GROQ], seen)
    result = await router.chat_completion({"model": "", "messages": [{"role": "user", "content": "hi"}]})
    assert result.provider.provider_id == "groq"
    assert "api.anthropic.com" not in seen and "api.cerebras.ai" not in seen


# ── the gateway (packages/llm) applies the same rule ────────────────────────────

def test_gateway_permits_uses_the_same_rules(monkeypatch):
    _mode(monkeypatch, "local_only")
    assert ip.permits("ollama", "http://localhost:11434", "qwen3.6:35b-a3b")
    assert not ip.permits("groq", GROQ.base_url, "llama")
    _mode(monkeypatch, "local_first_free_cloud")
    assert ip.permits("openrouter", "https://openrouter.ai/api/v1", "x/y:free")
    assert not ip.permits("openrouter", "https://openrouter.ai/api/v1", "x/y")


def test_describe_reports_the_mode_and_derived_switches(monkeypatch):
    _mode(monkeypatch, "local_first_free_cloud")
    d = ip.describe()
    assert d["privacy_mode"] == "local_first_free_cloud"
    assert d["allow_free_cloud"] is True and d["allow_paid_by_mode"] is False
    assert any(r["id"] == "groq" for r in d["billing"])


@pytest.mark.asyncio
async def test_local_slot_bounds_concurrency_per_local_endpoint(monkeypatch):
    import asyncio

    monkeypatch.setenv("LOCAL_MODEL_MAX_CONCURRENCY", "2")
    ip._slots.clear()
    active = peak = 0

    async def call(url):
        nonlocal active, peak
        async with ip.local_slot("ollama", url):
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

    await asyncio.gather(*(call("http://localhost:11434") for _ in range(8)))
    assert peak == 2
    active = peak = 0
    await asyncio.gather(*(call("https://api.groq.com/v1") for _ in range(8)))
    assert peak == 8  # remote endpoints are not throttled here


# ── review fixes (PR #2146) ─────────────────────────────────────────────────────

def test_google_is_free_only_for_listed_models(monkeypatch):
    """gemini-1.5-pro is paid: the google alias must not admit it as free cloud."""
    _mode(monkeypatch, "local_first_free_cloud")
    url = "https://generativelanguage.googleapis.com/v1beta/openai"
    assert ip.permits("google", url, "gemini-2.5-flash")
    assert ip.classify("google", url, "gemini-1.5-pro").billing == ip.UNKNOWN_BILLING
    assert not ip.permits("google", url, "gemini-1.5-pro")
    assert not ip.permits("google", url, None)


@pytest.mark.asyncio
async def test_router_checks_the_model_it_actually_sends(monkeypatch):
    """A provider kept for its free default must not carry a paid requested model."""
    _mode(monkeypatch, "local_first_free_cloud")
    await clear_cooldowns()
    sent: list[str] = []
    openrouter = ProviderConfig(provider_id="openrouter", type="openai",
                                base_url="https://openrouter.ai/api/v1", api_key="test-key",
                                default_model="vendor/model:free")
    router = ProviderRouter([openrouter], keep_order=True)

    async def fake_post(provider, payload, timeout_sec=300.0):
        sent.append(payload["model"])
        return httpx.Response(200, json={"model": payload["model"], "choices": [
            {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]})

    router._post_chat = fake_post  # type: ignore[method-assign]
    await router.chat_completion({"model": "vendor/paid-model",
                                  "messages": [{"role": "user", "content": "hi"}]})
    assert sent and all(m.endswith(":free") for m in sent)


def test_free_requested_model_keeps_a_provider_with_a_paid_default(monkeypatch):
    _mode(monkeypatch, "local_first_free_cloud")
    paid_default = ProviderConfig(provider_id="openrouter", type="openai",
                                  base_url="https://openrouter.ai/api/v1", api_key="test-key",
                                  default_model="vendor/paid-model")
    assert ip.filter_providers([paid_default])[0] == []
    assert ip.filter_providers([paid_default], model="vendor/model:free")[0] == [paid_default]


def test_local_first_puts_local_endpoints_ahead_keeping_order(monkeypatch):
    items = [GROQ, CEREBRAS, LOCAL, TUNNEL]
    _mode(monkeypatch, "local_first_free_cloud")
    assert ip.local_first(items, lambda p: p.base_url) == [LOCAL, GROQ, CEREBRAS, TUNNEL]
    _mode(monkeypatch, "explicit_paid")
    assert ip.local_first(items, lambda p: p.base_url) == items


@pytest.mark.asyncio
async def test_failover_chain_refuses_a_remote_provider_in_local_only(monkeypatch):
    """call_llm's fallback chain must not send what the primary router refused."""
    from types import SimpleNamespace

    from packages.ai import failover_client as fc

    _mode(monkeypatch, "local_only")
    nvidia = SimpleNamespace(id="nvidia", base_url="https://integrate.api.nvidia.com/v1",
                             api_key="test-key", models=["nemotron"], keys=[])
    fm = SimpleNamespace(resolve_model=lambda provider, model: "nemotron")

    def no_network(*args, **kwargs):
        raise AssertionError("a blocked provider was contacted")

    monkeypatch.setattr(fc, "_build_request", no_network)
    result, why = await fc._try_provider(nvidia, {"model": "nemotron", "messages": []}, fm,
                                         [], 5.0, budget=SimpleNamespace(spent=lambda: False,
                                                                         charge=lambda: None))
    assert result is None and "inference policy" in why


@pytest.mark.asyncio
async def test_local_concurrency_follows_a_changed_control(monkeypatch):
    import asyncio

    ip._slots.clear()
    monkeypatch.setenv("LOCAL_MODEL_MAX_CONCURRENCY", "2")
    async with ip.local_slot("ollama", "http://localhost:11434"):
        pass
    monkeypatch.setenv("LOCAL_MODEL_MAX_CONCURRENCY", "1")
    active = peak = 0

    async def call():
        nonlocal active, peak
        async with ip.local_slot("ollama", "http://localhost:11434"):
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

    await asyncio.gather(*(call() for _ in range(4)))
    assert peak == 1


@pytest.mark.asyncio
async def test_a_lowered_limit_also_holds_back_requests_queued_before_the_change(monkeypatch):
    """Two hold capacity 2, a third queues, the limit drops to 1: never two running after."""
    import asyncio

    ip._slots.clear()
    monkeypatch.setenv("LOCAL_MODEL_MAX_CONCURRENCY", "2")
    url = "http://localhost:11434"
    release_first, release_second = asyncio.Event(), asyncio.Event()
    running: list[str] = []
    peak_after_change = 0

    async def hold(name, until):
        nonlocal peak_after_change
        async with ip.local_slot("ollama", url):
            running.append(name)
            if lowered.is_set():
                peak_after_change = max(peak_after_change, len(running))
            await until.wait()
            running.remove(name)

    lowered = asyncio.Event()
    a = asyncio.create_task(hold("a", release_first))
    b = asyncio.create_task(hold("b", release_second))
    await asyncio.sleep(0.01)
    queued = asyncio.create_task(hold("queued", asyncio.Event()))  # waits on the full limiter
    await asyncio.sleep(0.01)
    monkeypatch.setenv("LOCAL_MODEL_MAX_CONCURRENCY", "1")
    lowered.set()
    late = asyncio.create_task(hold("late", asyncio.Event()))  # arrives under the new limit
    await asyncio.sleep(0.01)
    release_first.set()  # one holder left: the limit of 1 is still full
    await asyncio.sleep(0.01)
    assert running == ["b"]
    release_second.set()
    await asyncio.sleep(0.01)
    assert len(running) == 1 and peak_after_change == 1
    for task in (queued, late):
        task.cancel()
    await asyncio.gather(a, b, queued, late, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_queued_request_rereads_a_lowered_limit_with_no_new_request(monkeypatch):
    """Two hold capacity 2, one queues, the limit drops to 1, nothing else arrives."""
    import asyncio

    ip._slots.clear()
    monkeypatch.setenv("LOCAL_MODEL_MAX_CONCURRENCY", "2")
    url = "http://localhost:11434"
    gates = {name: asyncio.Event() for name in ("a", "b", "queued")}
    running: list[str] = []

    async def hold(name):
        async with ip.local_slot("ollama", url):
            running.append(name)
            await gates[name].wait()
            running.remove(name)

    tasks = [asyncio.create_task(hold("a")), asyncio.create_task(hold("b"))]
    await asyncio.sleep(0.01)
    tasks.append(asyncio.create_task(hold("queued")))
    await asyncio.sleep(0.01)
    monkeypatch.setenv("LOCAL_MODEL_MAX_CONCURRENCY", "1")
    gates["a"].set()
    await asyncio.sleep(0.01)
    assert running == ["b"]  # the queued request read the new limit of 1 when it woke
    gates["b"].set()
    await asyncio.sleep(0.01)
    assert running == ["queued"]
    gates["queued"].set()
    await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_the_gateway_client_never_follows_a_redirect_to_another_host():
    """A local endpoint answering 307 to a public host must not get the prompt re-sent there."""
    import httpx
    from packages.llm.router import LLMRouter

    router = LLMRouter()
    client = await router._http()
    try:
        assert client.follow_redirects is False
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url.host)
            if request.url.host == "localhost":
                return httpx.Response(307, headers={"location": "https://cloud.example/v1/chat"})
            return httpx.Response(200, json={})

        client._transport = httpx.MockTransport(handler)
        resp = await client.post("http://localhost:11434/v1/chat", json={"prompt": "secret"})
        assert resp.status_code == 307 and seen == ["localhost"]
    finally:
        await client.aclose()


def test_mistral_free_plan_serves_local_first_free_cloud():
    """Blocked as unknown_billing it left four free clouds that all 429 together."""
    from packages.ai import inference_policy as ip
    from packages.config.inference_settings import LOCAL_FIRST_FREE_CLOUD, LOCAL_ONLY

    c = ip.classify("mistral", "https://api.mistral.ai/v1", "mistral-large-latest")
    assert c.billing == ip.CLOUD_FREE_TIER
    assert ip.decide(c, LOCAL_FIRST_FREE_CLOUD).allowed
    assert not ip.decide(c, LOCAL_ONLY).allowed


# ── DeepSeek charges for use: explicit_paid alone does not allow it (2026-12-31) ──

DEEPSEEK = ProviderConfig(provider_id="deepseek", type="openai", base_url="https://api.deepseek.com/v1",
                          api_key="test-key", default_model="deepseek-chat")
RENAMED = ProviderConfig(provider_id="my deepseek", type="openai", base_url="https://api.deepseek.com",
                         api_key="test-key", default_model="deepseek-chat")


@pytest.mark.parametrize("mode,paid,allowed", [
    ("explicit_paid", False, False), ("explicit_paid", True, True),
    ("local_first_free_cloud", True, False), ("local_only", True, False),
])
def test_deepseek_needs_the_mode_and_paid_access(monkeypatch, mode, paid, allowed):
    _mode(monkeypatch, mode)
    monkeypatch.setattr("services.brain_failover.paid_providers_allowed", lambda: paid)
    for provider in (DEEPSEEK, RENAMED):
        assert ip.permits(provider.provider_id, provider.base_url, "deepseek-chat") is allowed
        assert (provider in ip.filter_providers([provider, LOCAL])[0]) is allowed


@pytest.mark.parametrize("paid", [True, False])
def test_a_trailing_dot_in_the_address_does_not_hide_deepseek(monkeypatch, paid):
    from packages.ai import inference_policy as ip

    monkeypatch.setattr("services.brain_failover.paid_providers_allowed", lambda: paid)
    seen = ip.classify("my-provider", "https://api.deepseek.com./v1")
    assert ip.decide(seen, ip.cfg.EXPLICIT_PAID).allowed is paid
