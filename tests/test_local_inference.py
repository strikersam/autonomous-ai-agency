"""tests/test_local_inference.py — local inference status, recommendations and warm-up.

Endpoints are served by a fake HTTP server (``httpx.MockTransport``): an Ollama with two
installed models (one loaded, with tool capability), an OpenAI compatible server, and
endpoints that refuse, time out or answer 401. Recommendations only name installed
models that fit; otherwise they suggest a pull command and never download. Warm-up loads
only an installed model that fits, and the routes are admin only.
"""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from packages.ai import local_inference as li

GIB = 1024 ** 3
CALLS: list[str] = []


def _ollama(request: httpx.Request) -> httpx.Response:
    CALLS.append(f"{request.method} {request.url.path}")
    path = request.url.path
    if path == "/api/tags":
        return httpx.Response(200, json={"models": [
            {"name": "big:35b", "size": 23 * GIB, "details": {"parameter_size": "35B",
                                                             "quantization_level": "Q4_K_M"}},
            {"name": "small:7b", "size": 5 * GIB, "details": {"parameter_size": "7.6B"}},
            {"name": "embed", "size": GIB // 4, "details": {"parameter_size": "137M"}}]})
    if path == "/api/ps":
        return httpx.Response(200, json={"models": [{"name": "big:35b", "size_vram": 22 * GIB}]})
    if path == "/api/show":
        name = request.read().decode()
        caps = (["completion", "tools", "thinking"] if "big" in name else
                ["embedding"] if "embed" in name else ["completion"])
        return httpx.Response(200, json={"capabilities": caps,
                                         "model_info": {"qwen.context_length": 262144}})
    if path == "/api/generate":
        return httpx.Response(200, json={"done": True})
    return httpx.Response(404)


def _route(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    if host in ("ollama.local", "127.0.0.1"):
        return _ollama(request)
    if host == "lmstudio.local":
        return httpx.Response(200, json={"data": [{"id": "phi-4"}]})
    if host == "locked.local":
        return httpx.Response(401)
    if host == "slow.local":
        raise httpx.ReadTimeout("slow", request=request)
    raise httpx.ConnectError("refused", request=request)


def _p(pid, kind, base, enabled=True):
    return SimpleNamespace(id=pid, kind=kind, base_url=base, enabled=enabled, max_concurrency=2)


@pytest.fixture
def client():
    CALLS.clear()
    return httpx.AsyncClient(transport=httpx.MockTransport(_route))


@pytest.fixture
def plenty(monkeypatch):
    monkeypatch.setattr(li, "hardware", lambda: li.Hardware(platform="test", ram_total_bytes=96 * GIB,
                                                           ram_available_bytes=64 * GIB))


@pytest.mark.asyncio
async def test_ollama_models_capabilities_and_loaded_state(client):
    st = await li.probe(_p("ollama", "ollama", "http://ollama.local:11434/v1"), client)
    assert st.reachable and st.local_host and st.failure is None
    big = next(m for m in st.models if m.name == "big:35b")
    assert big.loaded and big.vram_bytes == 22 * GIB and "tools" in big.capabilities
    assert big.context_length == 262144 and big.quantization == "Q4_K_M"
    assert not any(c.startswith("POST /api/generate") for c in CALLS)  # probing loads nothing


@pytest.mark.asyncio
@pytest.mark.parametrize("base, failure", [
    ("http://gone.local:1/v1", li.UNREACHABLE), ("http://slow.local/v1", li.TIMEOUT),
    ("http://locked.local/v1", li.UNAUTHORIZED), ("", li.NOT_FOUND)])
async def test_failures_are_classified_never_raised(client, base, failure):
    st = await li.probe(_p("x", "lmstudio", base), client)
    assert not st.reachable and st.failure == failure


@pytest.mark.asyncio
async def test_openai_compatible_endpoint_lists_models(client):
    st = await li.probe(_p("lmstudio", "lmstudio", "http://lmstudio.local:1234/v1"), client)
    assert st.reachable and [m.name for m in st.models] == ["phi-4"]


@pytest.mark.asyncio
async def test_a_public_host_is_not_counted_as_local(client):
    st = await li.probe(_p("tunnel", "ollama", "https://abc.ngrok.app"), client)
    assert st.local_host is False


@pytest.mark.asyncio
async def test_recommendations_use_installed_models_that_fit(client, plenty):
    st = await li.status([_p("ollama", "ollama", "http://ollama.local:11434")], client)
    recs = {r.role: r for r in st.recommendations}
    assert recs["coder"].model == "big:35b" and recs["coder"].reason == "already loaded"
    assert recs["summariser"].model == "big:35b"  # a loaded model costs no more memory
    assert recs["embedding"].model == "embed"
    assert st.never_downloads is True


@pytest.mark.asyncio
async def test_with_little_memory_only_a_pull_is_suggested(client, monkeypatch):
    monkeypatch.setattr(li, "hardware", lambda: li.Hardware(platform="t", ram_available_bytes=4 * GIB))
    st = await li.status([_p("lm", "lmstudio", "http://gone.local/v1")], client)
    coder = next(r for r in st.recommendations if r.role == "coder")
    assert coder.model is None and coder.suggest_pull is None  # nothing fits in 3.2 GiB
    summ = next(r for r in st.recommendations if r.role == "summariser")
    assert summ.suggest_pull == "ollama pull qwen3:4b"
    assert not any("pull" in c for c in CALLS)


@pytest.mark.asyncio
async def test_warm_up_loads_only_an_installed_model_that_fits(client, monkeypatch):
    monkeypatch.setattr(li, "hardware", lambda: li.Hardware(platform="t", ram_available_bytes=8 * GIB))
    ollama = _p("ollama", "ollama", "http://127.0.0.1:11434")  # warm-up: this machine only
    assert (await li.warm_up(ollama, "small:7b", client))["already"] is False
    assert "POST /api/generate" in CALLS
    assert (await li.warm_up(ollama, "big:35b", client))["already"] is True  # loaded already
    with pytest.raises(li.WarmUpRefused, match="not installed"):
        await li.warm_up(ollama, "giant:405b", client)
    monkeypatch.setattr(li, "hardware", lambda: li.Hardware(platform="t", ram_available_bytes=2 * GIB))
    with pytest.raises(li.WarmUpRefused, match="larger"):
        await li.warm_up(ollama, "small:7b", client)
    with pytest.raises(li.WarmUpRefused, match="Ollama"):
        await li.warm_up(_p("lm", "lmstudio", "http://lmstudio.local/v1"), "phi-4", client)


@pytest.mark.asyncio
async def test_warm_up_refuses_when_free_memory_is_unknown(client, monkeypatch):
    monkeypatch.setattr(li, "hardware", lambda: li.Hardware(platform="t"))  # psutil unavailable
    CALLS.clear()
    with pytest.raises(li.WarmUpRefused, match="unknown"):
        await li.warm_up(_p("ollama", "ollama", "http://127.0.0.1:11434"), "small:7b", client)
    assert "POST /api/generate" not in CALLS


def test_routes_are_admin_only(monkeypatch):
    from backend.server import app, get_current_user

    holder = {"user": {"_id": "u", "role": "user"}}

    def _user():
        if holder["user"] is None:
            raise HTTPException(status_code=401, detail="Not authenticated")
        return holder["user"]

    app.dependency_overrides[get_current_user] = _user
    monkeypatch.setattr(li, "local_providers", lambda: [])
    try:
        c = TestClient(app, raise_server_exceptions=False)
        assert c.get("/api/providers/local-status").status_code == 403
        holder["user"] = None
        assert c.get("/api/providers/local-status").status_code == 401
        holder["user"] = {"_id": "a", "role": "admin"}
        body = c.get("/api/providers/local-status").json()
        assert body["endpoints"] == [] and body["never_downloads"] is True
        r = c.post("/api/providers/local-warm", json={"provider_id": "nope", "model": "m"})
        assert r.status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_without_a_loaded_model_summaries_prefer_the_smaller_one():
    ep = li.EndpointStatus(provider_id="o", kind="ollama", base_url="http://x", enabled=True,
                           local_host=True, reachable=True, models=[
        li.LocalModel(name="big", parameter_size="35B", capabilities=["completion", "tools"]),
        li.LocalModel(name="small", parameter_size="7B", capabilities=["completion"])])
    recs = {r.role: r.model for r in li.recommend([ep], li.Hardware(platform="t"))}
    assert recs["summariser"] == "small" and recs["coder"] == "big"


@pytest.mark.asyncio
async def test_warm_up_refuses_a_server_elsewhere_on_the_network(client, monkeypatch):
    """The memory check reads this machine, so it cannot vouch for another host."""
    monkeypatch.setattr(li, "hardware", lambda: li.Hardware(platform="t", ram_available_bytes=64 * GIB))
    CALLS.clear()
    with pytest.raises(li.WarmUpRefused, match="this machine"):
        await li.warm_up(_p("ollama", "ollama", "http://ollama.local:11434"), "small:7b", client)
    assert "POST /api/generate" not in CALLS


@pytest.mark.asyncio
async def test_a_malformed_base_url_is_a_classified_failure(client):
    st = await li.probe(_p("bad", "ollama", "http://[::1"), client)
    assert st.reachable is False and st.failure


@pytest.mark.asyncio
async def test_discovery_sends_the_configured_key(monkeypatch):
    seen: list[str | None] = []

    def handler(request):
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"data": [{"id": "phi-4"}]})

    monkeypatch.setenv("LMSTUDIO_TEST_KEY", "test-key")
    prov = _p("lm", "lmstudio", "http://lmstudio.local/v1")
    prov.key_env = ["LMSTUDIO_TEST_KEY"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        st = await li.probe(prov, c)
    assert st.reachable and seen == ["Bearer test-key"]


@pytest.mark.asyncio
async def test_warm_up_rechecks_free_memory_after_waiting_for_its_slot(client, monkeypatch):
    """Memory fits when asked, but not once the slot is free (another load used it)."""
    readings = iter([8 * GIB, 2 * GIB])  # before the slot, then under the slot
    monkeypatch.setattr(li, "hardware",
                        lambda: li.Hardware(platform="t", ram_available_bytes=next(readings)))
    CALLS.clear()
    with pytest.raises(li.WarmUpRefused, match="larger"):
        await li.warm_up(_p("ollama", "ollama", "http://127.0.0.1:11434"), "small:7b", client)
    assert "POST /api/generate" not in CALLS


@pytest.mark.asyncio
async def test_an_ollama_behind_a_key_gets_it_on_discovery_and_warm_up(monkeypatch):
    """/api/tags, /api/ps, /api/show and /api/generate all carry the configured key."""
    seen: dict[str, str | None] = {}

    def handler(request):
        seen[request.url.path] = request.headers.get("authorization")
        if request.headers.get("authorization") != "Bearer test-key":
            return httpx.Response(401)
        return _ollama(request)

    monkeypatch.setenv("OLLAMA_TEST_KEY", "test-key")
    monkeypatch.setattr(li, "hardware", lambda: li.Hardware(platform="t", ram_available_bytes=64 * GIB))
    prov = _p("ollama", "ollama", "http://127.0.0.1:11434")
    prov.key_env = ["OLLAMA_TEST_KEY"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert (await li.probe(prov, c)).reachable
        assert (await li.warm_up(prov, "small:7b", c))["already"] is False
    assert set(seen) == {"/api/tags", "/api/ps", "/api/show", "/api/generate"}
    assert set(seen.values()) == {"Bearer test-key"}


@pytest.mark.asyncio
async def test_the_fit_check_reads_only_the_target_model_on_the_short_timeout(client, monkeypatch):
    """Held inside a request slot, it must not walk every installed model on a 300 s timeout."""
    timeouts: list[object] = []
    real_send = client.send

    async def send(request, **kw):
        timeouts.append(request.extensions.get("timeout", {}).get("read"))
        return await real_send(request, **kw)

    monkeypatch.setattr(client, "send", send)
    monkeypatch.setattr(li, "hardware", lambda: li.Hardware(platform="t", ram_available_bytes=64 * GIB))
    CALLS.clear()
    await li.warm_up(_p("ollama", "ollama", "http://127.0.0.1:11434"), "small:7b", client)
    assert "POST /api/show" not in CALLS
    checks = [t for t, c in zip(timeouts, CALLS) if c.startswith("GET")]
    assert checks and all(t == li.PROBE_TIMEOUT_S for t in checks)
