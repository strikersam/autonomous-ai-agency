"""The operator's home-PC brain serves agent work while it answers (2026-12-13).

Regression: coding tasks ran on NVIDIA even with the home PC chosen as the brain,
because ``resolve_provider_for("internal_agent")`` only honoured BrainConfig roles
and otherwise took the free NVIDIA brain; and the internal agent sent NVIDIA's
model id whatever endpoint it was given. Local runs were also cut off by the
cloud-sized 120 s phase timeout.
"""
from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest

from services import operator_brain_live as live

PC = {
    "provider_id": "ollama-local",
    "name": "Home PC",
    "base_url": "https://pc.ngrok-free.dev/v1",
    "api_key": "test-proxy-key",
    "default_model": "qwen3.6:35b-a3b",
}
NVIDIA = ("https://integrate.api.nvidia.com/v1", {"Authorization": "Bearer nv"},
          "nvidia/nemotron-3-ultra-550b-a55b")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    live.reset_probe()
    monkeypatch.setattr(live, "operator_local_brain", lambda: dict(PC))
    yield
    live.reset_probe()


def _serve(monkeypatch, handler):
    """Answer the probe with *handler*; returns the list of requests it saw."""
    import packages.ai.router  # noqa: F401 - import before httpx is patched
    from packages.security.bedrock_guard import install_bedrock_http_guard

    install_bedrock_http_guard()  # wraps the real AsyncClient, not the stub below
    seen: list[httpx.Request] = []
    real = httpx.AsyncClient

    def _record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    class _Client(real):
        def __init__(self, *a, **kw):
            kw["transport"] = httpx.MockTransport(_record)
            super().__init__(*a, **kw)

    monkeypatch.setattr(live.httpx, "AsyncClient", _Client)
    return seen


async def test_live_pc_endpoint_uses_its_url_key_and_model(monkeypatch):
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={"models": [{"name": PC["default_model"]}]}))
    base, headers, model = await live.live_operator_endpoint()
    assert (base, model) == ("https://pc.ngrok-free.dev/v1", "qwen3.6:35b-a3b")
    assert headers == {"Authorization": "Bearer test-proxy-key"}
    assert str(seen[0].url) == "https://pc.ngrok-free.dev/api/tags"


async def test_pc_off_behind_tunnel_is_not_chosen(monkeypatch):
    _serve(monkeypatch, lambda r: httpx.Response(404, headers={"Ngrok-Error-Code": "ERR_NGROK_3200"}))
    assert await live.live_operator_endpoint() is None
    assert live.local_brain_serving() is False


async def test_unreachable_pc_is_not_chosen(monkeypatch):
    def _refuse(request):
        raise httpx.ConnectError("refused", request=request)

    _serve(monkeypatch, _refuse)
    assert await live.live_operator_endpoint() is None


async def test_probe_is_cached(monkeypatch):
    seen = _serve(monkeypatch, lambda r: httpx.Response(200, json={"models": [{"name": PC["default_model"]}]}))
    await live.live_operator_endpoint()
    await live.live_operator_endpoint()
    assert len(seen) == 1


async def test_no_operator_brain_means_no_local_endpoint(monkeypatch):
    monkeypatch.setattr(live, "operator_local_brain", lambda: None)
    assert await live.live_operator_endpoint() is None
    assert live.local_brain_serving() is False


async def _resolve(surface, local):
    async def _endpoint():
        return local

    with patch("backend.server._get_provider_policy", return_value={"allow_paid": False, "surfaces": {}}), \
         patch("backend.server._list_configured_provider_records", return_value=[]), \
         patch("packages.ai.brain_config.resolve_role_model_sync", return_value=None), \
         patch("packages.ai.brain.resolve_free_nvidia_brain", return_value=NVIDIA), \
         patch.object(live, "live_operator_endpoint", _endpoint):
        from services.workflow_orchestrator import resolve_provider_for
        return await resolve_provider_for(surface)


async def test_coding_agent_resolves_to_the_live_pc_before_nvidia():
    pc = ("https://pc.ngrok-free.dev/v1", {"Authorization": "Bearer test-proxy-key"}, "qwen3.6:35b-a3b")
    assert await _resolve("internal_agent", pc) == pc


async def test_local_first_prefers_live_pc_over_saved_cloud_brain(monkeypatch):
    """A saved cloud role must not bypass the live local-first task brain."""
    import packages.config.inference_settings as inference_settings
    from backend import server

    pc = ("https://pc.ngrok-free.dev/v1", {"Authorization": "Bearer test-proxy-key"},
          "qwen4:35b-a3b-q4_K_M")

    async def _endpoint():
        return pc

    monkeypatch.setattr(inference_settings, "privacy_mode",
                        lambda: inference_settings.LOCAL_FIRST_FREE_CLOUD)
    monkeypatch.setattr(live, "live_operator_endpoint", _endpoint)
    with patch.object(server, "_get_provider_policy",
                      return_value={"allow_paid": False, "surfaces": {}}), \
         patch.object(server, "_list_configured_provider_records", return_value=[{
             "provider_id": "nvidia-nim", "type": "openai-compatible",
             "base_url": NVIDIA[0], "api_key": "nv", "default_model": NVIDIA[2],
         }]), \
         patch("packages.ai.brain_config.resolve_role_model_sync", return_value=NVIDIA[2]):
        from services.workflow_orchestrator import resolve_provider_for

        assert await resolve_provider_for("internal_agent") == pc


async def test_coding_agent_falls_back_to_nvidia_when_the_pc_is_off():
    assert await _resolve("internal_agent", None) == NVIDIA


async def test_phase_and_run_timeouts_lift_only_while_the_pc_serves(monkeypatch):
    from services import orchestrator_queue, workflow_orchestrator

    monkeypatch.setattr(live, "local_brain_serving", lambda: True)
    assert workflow_orchestrator._phase_timeout() is None
    assert orchestrator_queue._run_timeout() is None

    monkeypatch.setattr(live, "local_brain_serving", lambda: False)
    assert workflow_orchestrator._phase_timeout() == workflow_orchestrator._PHASE_TIMEOUT_SEC
    assert orchestrator_queue._run_timeout() == orchestrator_queue._ORCHESTRATOR_TIMEOUT_SEC * 11


async def test_coding_agent_calls_the_pc_with_the_pcs_model(monkeypatch, tmp_path):
    """The internal agent used NVIDIA's model id whatever endpoint it was given."""
    from types import SimpleNamespace

    import services.workflow_orchestrator as wo
    from runtimes.adapters import internal_agent as ia
    from runtimes.base import TaskSpec

    seen: dict = {}

    class _Runner:
        def __init__(self, **kw):
            seen["base"] = kw.get("ollama_base")
            seen["headers"] = kw.get("provider_headers")

        async def run(self, **kw):
            seen["model"] = kw.get("requested_model")
            return {"report": "Read log_watcher.py; the marker is documented.", "changed_files": [],
                    "steps": [{"status": "applied"}]}

    async def _pc(surface):
        return ("https://pc.ngrok-free.dev/v1", {"Authorization": "Bearer test-proxy-key"},
                "qwen3.6:35b-a3b")

    async def _workspace(self, spec, base):
        return tmp_path, None

    monkeypatch.setattr(ia, "AgentRunner", _Runner)
    monkeypatch.setattr(wo, "resolve_provider_for", _pc)
    monkeypatch.setattr(ia, "_nvidia_provider_chain",
                        lambda: [SimpleNamespace(default_model="nvidia/nemotron-3-ultra-550b-a55b")])
    monkeypatch.setattr(ia.InternalAgentAdapter, "_open_workspace", _workspace)
    monkeypatch.setattr("packages.ai.brain_config.resolve_coding_model_preference", lambda *a, **k: None)

    result = await ia.InternalAgentAdapter().execute(
        TaskSpec(task_id="t1", instruction="Resolve the marker", workspace_path=str(tmp_path)))

    assert seen["base"] == "https://pc.ngrok-free.dev/v1"
    assert seen["model"] == "qwen3.6:35b-a3b"
    assert result.provider_used == "ollama"


async def test_limits_stay_on_until_the_pc_has_answered(monkeypatch):
    assert live.local_brain_serving() is False  # never probed
    _serve(monkeypatch, lambda r: httpx.Response(200, json={"models": [{"name": PC["default_model"]}]}))
    await live.live_operator_endpoint()
    assert live.local_brain_serving() is True


async def test_each_run_probes_the_pc_before_its_first_phase(monkeypatch):
    import services.workflow_orchestrator as wo

    calls = []

    async def _probe():
        calls.append(1)
        return None

    async def _golden(self, req, *, resume_run_id):
        calls.append("phase")
        return None

    monkeypatch.setattr(live, "live_operator_brain", _probe)
    monkeypatch.setattr(wo.WorkflowOrchestrator, "_execute_golden_path", _golden)
    monkeypatch.setattr("packages.config.autonomy_limits.kill_switch_engaged", lambda: False)
    req = wo.ExecutionRequest(request="probe test", user_id="u1", auto_approve=True)
    await wo.WorkflowOrchestrator().execute(req)
    assert calls == [1, "phase"]


def test_status_names_the_serving_operator_brain_without_secrets(monkeypatch):
    """The Providers screen badges this record; it must never carry the URL or key."""
    monkeypatch.setattr(live, "_probe", ("https://pc.ngrok-free.dev", True, 0.0))
    status = live.operator_brain_status()
    assert status == {"provider_id": "ollama-local", "serving": True}


def test_status_reports_a_brain_that_did_not_answer(monkeypatch):
    monkeypatch.setattr(live, "_probe", ("https://pc.ngrok-free.dev", False, 0.0))
    assert live.operator_brain_status() == {"provider_id": "ollama-local", "serving": False}


def test_status_without_an_operator_brain(monkeypatch):
    monkeypatch.setattr(live, "operator_local_brain", lambda: None)
    assert live.operator_brain_status() == {"provider_id": None, "serving": False}


def _saved_brain(monkeypatch, **fields):
    """Hold *fields* as the operator's saved BrainConfig in the real store's cache."""
    import time

    import packages.ai.brain_config as brain_config

    cfg = brain_config.BrainConfig(updated_by="admin@corp.com",
                                   updated_at="2026-12-20T10:00:00Z", **fields)
    store = brain_config.BrainConfigStore()
    store._cache, store._cache_at = cfg, time.monotonic()
    monkeypatch.setattr(brain_config, "_store", store)
    return cfg


async def _resolve_with(monkeypatch, records, surface="internal_agent", allow_paid=False):
    """resolve_provider_for(*surface*) with no live PC and only *records* configured."""
    import packages.config.inference_settings as inference_settings
    from backend import server

    async def _no_pc():
        return None

    monkeypatch.setattr(inference_settings, "privacy_mode",
                        lambda: inference_settings.LOCAL_FIRST_FREE_CLOUD)
    monkeypatch.setattr(live, "live_operator_endpoint", _no_pc)
    with patch.object(server, "_get_provider_policy",
                      return_value={"allow_paid": allow_paid, "surfaces": {}}), \
         patch.object(server, "_list_configured_provider_records", return_value=records):
        from services.workflow_orchestrator import resolve_provider_for

        return await resolve_provider_for(surface)


_NVIDIA_RECORD = {
    "provider_id": "nvidia-nim", "type": "openai-compatible",
    "base_url": "https://integrate.api.nvidia.com", "api_key": "nv",
    "default_model": NVIDIA[2],
}


async def test_saved_brain_model_runs_on_its_provider_when_no_record_defaults_to_it(monkeypatch):
    """A Brain-card model the NVIDIA record doesn't default to is still the one sent (2026-12-20).

    NVIDIA's record defaulted to the degraded nemotron-3-ultra; the operator picked
    qwen/qwen4-35b-a3b. Matching on the record's default model only fell through to
    the env NVIDIA default, and every task blocked at planning. The saved config sits
    in the real store, so the internal agent's surface must reach the planner's pick
    through the real role resolver.
    """
    _saved_brain(monkeypatch, primary_provider="nvidia", planner_model="qwen/qwen4-35b-a3b")

    base, headers, model = await _resolve_with(monkeypatch, [dict(_NVIDIA_RECORD)])

    assert model == "qwen/qwen4-35b-a3b"
    assert base == NVIDIA[0]
    assert headers == NVIDIA[1]


async def test_a_surface_without_a_brain_role_is_not_bound_to_the_saved_provider(monkeypatch):
    """The CEO surface has no Brain card role: its safe-default model is nobody's pick."""
    import packages.ai.brain as brain_policy

    _saved_brain(monkeypatch, primary_provider="groq", planner_model="qwen/qwen4-35b-a3b")
    monkeypatch.setattr(brain_policy, "resolve_free_nvidia_brain", lambda: NVIDIA)
    groq = {"provider_id": "groq", "type": "openai-compatible",
            "base_url": "https://api.groq.com/openai", "api_key": "gq", "default_model": "x"}

    assert await _resolve_with(monkeypatch, [groq], surface="ceo") == NVIDIA


async def test_a_saved_paid_provider_is_skipped_unless_paid_is_allowed(monkeypatch):
    """The paid kill-switch wins over the saved Brain provider too."""
    _saved_brain(monkeypatch, primary_provider="anthropic", planner_model="claude-x")
    claude = {"provider_id": "anthropic", "type": "anthropic",
              "base_url": "https://api.anthropic.com/", "api_key": "ak", "default_model": "y"}

    blocked = await _resolve_with(monkeypatch, [dict(claude)])
    allowed = await _resolve_with(monkeypatch, [dict(claude)], allow_paid=True)

    assert blocked[0] != "https://api.anthropic.com"
    assert allowed == ("https://api.anthropic.com",
                       {"x-api-key": "ak", "anthropic-version": "2023-06-01"}, "claude-x")


async def test_a_saved_provider_base_with_a_trailing_slash_gets_one_v1(monkeypatch):
    _saved_brain(monkeypatch, primary_provider="nvidia", planner_model="qwen/qwen4-35b-a3b")
    rec = dict(_NVIDIA_RECORD, base_url="https://integrate.api.nvidia.com/v1/")

    base, _headers, _model = await _resolve_with(monkeypatch, [rec])

    assert base == NVIDIA[0]


async def test_a_saved_base_ending_in_a_slash_does_not_double_the_v1_suffix():
    """A permitted base ``https://host/v1/`` became ``https://host/v1//v1`` (2026-12-20)."""
    from backend import server

    async def _endpoint():
        return None

    rec = {
        "provider_id": "nvidia-nim", "type": "openai-compatible",
        "base_url": "https://integrate.api.nvidia.com/v1/",
        "api_key": "nv", "default_model": "qwen/qwen4-35b-a3b",
    }
    with patch.object(server, "_get_provider_policy", return_value={"allow_paid": False, "surfaces": {}}), \
         patch.object(server, "_list_configured_provider_records", return_value=[rec]), \
         patch("packages.ai.brain_config.resolve_role_model_sync", return_value="qwen/qwen4-35b-a3b"), \
         patch("packages.ai.brain.resolve_free_nvidia_brain", return_value=None), \
         patch.object(live, "live_operator_endpoint", _endpoint):
        from services.workflow_orchestrator import resolve_provider_for

        base, headers, model = await resolve_provider_for("internal_agent")
    assert base == "https://integrate.api.nvidia.com/v1"
    assert headers == {"Authorization": "Bearer nv"}
    assert model == "qwen/qwen4-35b-a3b"


async def test_a_saved_anthropic_record_uses_native_headers_in_the_model_match_branch():
    """The saved record's key 401s on ``{base}/v1/messages`` when sent as Bearer."""
    from backend import server

    async def _endpoint():
        return None

    rec = {
        "provider_id": "anthropic", "type": "anthropic",
        "base_url": "https://api.anthropic.com",
        "api_key": "sk-ant-test", "default_model": "claude-sonnet-5",
    }
    with patch.object(server, "_get_provider_policy", return_value={"allow_paid": True, "surfaces": {}}), \
         patch.object(server, "_list_configured_provider_records", return_value=[rec]), \
         patch("packages.ai.brain_config.resolve_role_model_sync", return_value="claude-sonnet-5"), \
         patch("packages.ai.brain.resolve_free_nvidia_brain", return_value=None), \
         patch.object(live, "live_operator_endpoint", _endpoint):
        from services.workflow_orchestrator import resolve_provider_for

        base, headers, model = await resolve_provider_for("internal_agent")
    assert base == "https://api.anthropic.com"
    assert headers == {"x-api-key": "sk-ant-test", "anthropic-version": "2023-06-01"}
    assert model == "claude-sonnet-5"


async def test_a_cold_cache_still_honours_the_saved_planner_model(monkeypatch):
    """The resolver's sync read answers with the env default while the cache is cold.

    That default can match a record's ``default_model`` and return before the saved
    config is read, so the operator's pick was ignored until some other path warmed
    the cache (2026-12-21).
    """
    import packages.ai.brain_config as bc
    from backend import server

    saved = bc.BrainConfig(
        primary_provider="nvidia",
        planner_model="qwen/qwen4-35b-a3b",
        executor_model="qwen/qwen4-35b-a3b",
        verifier_model="qwen/qwen4-35b-a3b",
        judge_model="qwen/qwen4-35b-a3b",
        updated_at="2026-12-21T09:00:00Z",
        updated_by="admin@corp.com",
    )

    async def _get_cfg():
        return saved

    async def _endpoint():
        return None

    rec = {
        "provider_id": "nvidia-nim", "type": "openai-compatible",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "api_key": "nv", "default_model": "nvidia/nemotron-3-ultra-550b-a55b",
    }
    monkeypatch.setattr(bc, "_store", None)  # cold: saved_role_model returns None
    monkeypatch.setenv("AGENT_PLANNER_MODEL", "nvidia/nemotron-3-ultra-550b-a55b")
    monkeypatch.setattr(bc, "get_brain_config", _get_cfg)
    with patch.object(server, "_get_provider_policy", return_value={"allow_paid": False, "surfaces": {}}), \
         patch.object(server, "_list_configured_provider_records", return_value=[rec]), \
         patch("packages.ai.brain.resolve_free_nvidia_brain", return_value=None), \
         patch.object(live, "live_operator_endpoint", _endpoint):
        from services.workflow_orchestrator import resolve_provider_for

        base, headers, model = await resolve_provider_for("internal_agent")
    assert model == "qwen/qwen4-35b-a3b"
    assert base == "https://integrate.api.nvidia.com/v1"
    assert headers == {"Authorization": "Bearer nv"}
