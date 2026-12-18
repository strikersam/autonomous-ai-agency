"""PROVIDER_PRIVACY_MODE at the moment of sending (PR #2146, fifth review round).

The mode is live: a request admitted under one mode can wait (pacing, a bulkhead slot)
while the operator changes it. Each path checks again right before it sends. And under
``local_first_free_cloud`` embeddings, like chat, go to a local endpoint first.
"""
from __future__ import annotations

import httpx
import pytest

from packages.ai import inference_policy as ip
from packages.llm import budget as llm_budget
from packages.llm import cache as llm_cache
from packages.llm import config as llm_config
from packages.llm import health as llm_health
from packages.llm import keys as llm_keys
from packages.llm import metrics as llm_metrics
from packages.llm import registry as llm_registry
from packages.llm import router as llm_router

PROVIDERS_YAML = """
providers:
  groq:
    kind: openai
    base_url: https://groq.test/v1
    key_env: [GROQ_TEST_KEY]
    tier: free
    priority: 1
  vllm:
    kind: vllm
    enabled: true
    requires_key: false
    base_url: http://127.0.0.1:8000/v1
    tier: local
    priority: 10
"""

MODELS_YAML = """
models:
  cloud-chat:
    provider: groq
    context_window: 8192
    priority: 1
  cloud-embed:
    provider: groq
    supports_embeddings: true
    supports_chat: false
    priority: 1
  local-embed:
    provider: vllm
    supports_embeddings: true
    supports_chat: false
    priority: 10
"""

ROUTING_YAML = """
routing:
  strategy: priority
  retry: {max_attempts: 1, base_delay_sec: 0.0, max_delay_sec: 0.0, jitter: 0.0, budget_sec: 10.0}
"""


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    for name, text in (("providers.yaml", PROVIDERS_YAML), ("models.yaml", MODELS_YAML),
                       ("routing.yaml", ROUTING_YAML)):
        (tmp_path / name).write_text(text, encoding="utf-8")
    monkeypatch.setenv("LLM_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("GROQ_TEST_KEY", "test-key")
    for name in ("NVIDIA_API_KEY", "GROQ_API_KEY", "CEREBRAS_API_KEY", "GEMINI_API_KEY",
                 "GOOGLE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OLLAMA_BASE",
                 "OLLAMA_BASE_URL", "OLLAMA_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PROVIDER_PRIVACY_MODE", "local_first_free_cloud")
    ip.reset_cache()
    for module in (llm_config, llm_registry, llm_health, llm_keys,
                   llm_cache, llm_budget, llm_metrics, llm_router):
        module.reset()
    seen: list[str] = []

    def install(handler):
        def recording(request):
            seen.append(request.url.host)
            return handler(request)
        router = llm_router.get_router()
        router._client = httpx.AsyncClient(transport=httpx.MockTransport(recording))
        return router

    yield install, seen
    for module in (llm_config, llm_registry, llm_health, llm_keys,
                   llm_cache, llm_budget, llm_metrics, llm_router):
        module.reset()
    ip.reset_cache()


def _vector(request):
    return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.5, 0.5]}]})


@pytest.mark.asyncio
async def test_embeddings_try_the_local_embedder_before_a_higher_priority_cloud_one(gateway):
    install, seen = gateway
    router = install(_vector)
    assert await router.embed(["hello"]) == [[0.5, 0.5]]
    assert seen == ["127.0.0.1"]


@pytest.mark.asyncio
async def test_a_failing_local_embedder_still_falls_back_to_free_cloud(gateway):
    install, seen = gateway

    def handler(request):
        return httpx.Response(500) if request.url.host == "127.0.0.1" else _vector(request)

    router = install(handler)
    assert await router.embed(["hello"]) == [[0.5, 0.5]]
    assert seen == ["127.0.0.1", "groq.test"]


@pytest.mark.asyncio
async def test_a_chat_queued_for_its_slot_obeys_a_mode_changed_meanwhile(gateway, monkeypatch):
    """Admitted under free cloud; local_only lands while it waits for the bulkhead."""
    install, seen = gateway
    router = install(lambda r: httpx.Response(200, json={"model": "cloud-chat", "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}))
    real_slot = router._bulkhead.slot

    def slot(provider_id, timeout):
        monkeypatch.setenv("PROVIDER_PRIVACY_MODE", "local_only")  # the operator, mid-wait
        return real_slot(provider_id, timeout=timeout)

    monkeypatch.setattr(router._bulkhead, "slot", slot)
    from packages.llm.types import LLMRequest
    calls: list[str] = []
    real_slot_counter = slot

    def counting(provider_id, timeout):
        calls.append(provider_id)
        return real_slot_counter(provider_id, timeout)

    monkeypatch.setattr(router._bulkhead, "slot", counting)
    try:
        await router.chat(LLMRequest(messages=[{"role": "user", "content": "hi"}]))
    except Exception:  # noqa: BLE001 - the outcome is what was sent, not how it failed
        pass
    assert calls == ["groq"]  # it did wait for groq's slot ...
    assert "groq.test" not in seen  # ... and then did not send there


@pytest.mark.asyncio
async def test_provider_router_checks_again_after_pacing(monkeypatch):
    """ProviderRouter: the mode changes during the pacing wait; the cloud call is not sent."""
    from packages.ai import rate_limiter
    from packages.ai.router import ProviderConfig, ProviderRouter

    monkeypatch.setenv("PROVIDER_PRIVACY_MODE", "local_first_free_cloud")
    ip.reset_cache()
    groq = ProviderConfig(provider_id="groq", type="openai", base_url="https://api.groq.com/openai/v1",
                          api_key="test-key", default_model="llama")
    router = ProviderRouter([groq], keep_order=True)
    sent: list[str] = []

    async def fake_post(provider, payload, timeout_sec=300.0):
        sent.append(provider.provider_id)
        return httpx.Response(200, json={"model": "m", "choices": [
            {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]})

    async def pace(provider_id):
        monkeypatch.setenv("PROVIDER_PRIVACY_MODE", "local_only")

    router._post_chat = fake_post  # type: ignore[method-assign]
    monkeypatch.setattr(rate_limiter, "pace", pace)
    with pytest.raises(Exception):
        await router.chat_completion({"model": "", "messages": [{"role": "user", "content": "hi"}]})
    assert sent == []


@pytest.mark.asyncio
async def test_a_request_refused_at_send_costs_no_budget_and_no_cooldown(monkeypatch):
    """Refused after pacing: no RPM accounting, no provider cooldown, no watchdog strike."""
    from packages.ai import rate_limiter
    from packages.ai import router as router_mod
    from packages.ai.router import ProviderConfig, ProviderRouter

    monkeypatch.setenv("PROVIDER_PRIVACY_MODE", "local_first_free_cloud")
    ip.reset_cache()
    calls: list[str] = []

    class Director:
        def record_start(self, pid):
            calls.append("start:" + pid)

        def record_end(self, pid, **kw):
            calls.append("end:" + pid)

    async def cooled(pid, secs=None):
        calls.append("cooldown:" + pid)

    async def pace(provider_id):
        monkeypatch.setenv("PROVIDER_PRIVACY_MODE", "local_only")

    monkeypatch.setattr(router_mod, "_get_director", lambda: Director())
    monkeypatch.setattr(router_mod, "mark_provider_failed", cooled)
    monkeypatch.setattr(router_mod, "_notify_watchdog",
                        lambda pid, **kw: calls.append("watchdog:" + pid))
    monkeypatch.setattr(rate_limiter, "pace", pace)
    groq = ProviderConfig(provider_id="groq", type="openai", base_url="https://api.groq.com/openai/v1",
                          api_key="test-key", default_model="llama")
    router = ProviderRouter([groq], keep_order=True)
    with pytest.raises(Exception):
        await router.chat_completion({"model": "", "messages": [{"role": "user", "content": "hi"}]})
    assert calls == []


@pytest.mark.asyncio
async def test_the_failover_chain_checks_each_model_before_it_sends(monkeypatch):
    """The legacy chain: the mode changes while the first model's call is in flight."""
    from types import SimpleNamespace

    from packages.ai import failover_client as fc

    monkeypatch.setenv("PROVIDER_PRIVACY_MODE", "local_first_free_cloud")
    ip.reset_cache()
    groq = SimpleNamespace(id="groq", base_url="https://api.groq.com/openai/v1",
                           api_key="test-key", models=["a", "b"], keys=[])
    fm = SimpleNamespace(resolve_model=lambda provider, model: "a",
                         record_failure=lambda *a, **k: None)
    sent: list[str] = []

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json, headers):
            sent.append(json["model"])
            monkeypatch.setenv("PROVIDER_PRIVACY_MODE", "local_only")  # lands mid-call
            return httpx.Response(404, json={"error": "model not found"})

    monkeypatch.setattr(fc, "_models_to_try", lambda provider, model: ["a", "b"])
    monkeypatch.setattr(fc, "_build_request", lambda provider, api_key=None: ("u", {}, False))
    monkeypatch.setattr(fc.httpx, "AsyncClient", Client)
    charged: list[int] = []
    await fc._try_provider(groq, {"model": "a", "messages": []}, fm, [], 5.0,
                           budget=SimpleNamespace(spent=lambda: False,
                                                  charge=lambda: charged.append(1)))
    assert sent == ["a"] and len(charged) == 1
