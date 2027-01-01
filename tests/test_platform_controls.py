"""Tests for the dashboard platform-controls surface.

Covers the three things that would make this feature a liability rather than a
convenience:

1. The catalogue must describe reality — every control's key must be an
   environment variable some code actually reads, or the dashboard is lying
   about what its switches do.
2. The override endpoint must be an allow-list, not a general ``os.environ``
   write primitive. A secret must be unreachable through it.
3. Applying an override must not have side effects beyond the keys it touched —
   in particular it must not re-mint the JWT secret (which would sign every
   user out) or rewrite runtime routing policy the manager set for itself.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from packages.config import control_overrides
from packages.config.control_registry import (
    GROUPS,
    KIND_CHOICE,
    KIND_NUMBER,
    KIND_TOGGLE,
    all_controls,
    coerce,
    controls_by_group,
    get_control,
    is_controllable,
)

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", "node_modules", "graphify-out", ".venv", "venv", "__pycache__", "tests"}


def _python_sources() -> str:
    """Every non-test Python file in the repo, concatenated."""
    chunks: list[str] = []
    for path in ROOT.rglob("*.py"):
        if any(part in SKIP_DIRS for part in path.relative_to(ROOT).parts):
            continue
        chunks.append(path.read_text(encoding="utf-8", errors="ignore"))
    return "\n".join(chunks)


# ── 1. The catalogue describes reality ────────────────────────────────────────


def test_every_control_key_is_read_somewhere_in_the_source():
    """A control for a variable nothing reads would be a dead switch in the UI."""
    blob = _python_sources()
    orphans = [c.key for c in all_controls() if f'"{c.key}"' not in blob and f"'{c.key}'" not in blob]
    assert orphans == [], f"controls with no reader in the source: {orphans}"


def test_control_keys_are_unique():
    keys = [c.key for c in all_controls()]
    assert len(keys) == len(set(keys))


def test_every_control_belongs_to_a_declared_group():
    group_ids = {g.id for g in GROUPS}
    assert {c.group for c in all_controls()} <= group_ids


def test_every_group_is_non_empty_and_rendered():
    rendered = controls_by_group()
    assert rendered, "the dashboard would render an empty page"
    assert all(g["controls"] for g in rendered)


def test_choice_controls_declare_their_default_as_an_option():
    """Otherwise the dashboard select would render with nothing selected."""
    for control in all_controls():
        if control.kind != KIND_CHOICE:
            continue
        values = {o.value for o in control.options}
        assert control.default in values, f"{control.key} default {control.default!r} not in {values}"


def test_toggle_defaults_are_boolean_strings():
    for control in all_controls():
        if control.kind == KIND_TOGGLE:
            assert control.default in ("true", "false"), control.key


def test_number_defaults_parse_and_sit_inside_their_bounds():
    for control in all_controls():
        if control.kind != KIND_NUMBER:
            continue
        value = int(control.default)
        if control.minimum is not None:
            assert value >= control.minimum, control.key
        if control.maximum is not None:
            assert value <= control.maximum, control.key


def test_agency_tick_minutes_throttle_exists():
    """The call-volume throttle is present, numeric, and defaults to the calmer
    free-tier cadence (agency.py reads AGENCY_TICK_MINUTES with the same default)."""
    import agent.agency as agency
    spec = get_control("AGENCY_TICK_MINUTES")
    assert spec is not None and spec.kind == KIND_NUMBER
    assert spec.group == "autonomy"
    assert int(spec.default) == 60  # free plan: 5 GB/month of outbound bandwidth
    assert agency.TICK_INTERVAL_MINUTES == int(spec.default) or "AGENCY_TICK_MINUTES" in os.environ


def test_no_secret_is_exposed_as_a_control():
    """Secrets stay environment-only per the repository constitution."""
    banned = ("_API_KEY", "_TOKEN", "_SECRET", "PASSWORD", "_KEY_ID")
    # Token *counts* (LLM tokens), not credentials — named allow-list, not a pattern.
    token_counts = {"GATEWAY_TOKENS_PER_MINUTE", "GATEWAY_TOKENS_PER_DAY", "AGENT_USER_TOKENS_PER_DAY"}
    leaked = [
        c.key for c in all_controls()
        if c.key not in token_counts and any(c.key.endswith(b) or b in c.key for b in banned)
    ]
    assert leaked == [], f"secret-shaped keys in the control catalogue: {leaked}"


# ── 2. Validation is an allow-list ────────────────────────────────────────────


def test_unknown_key_is_rejected():
    assert not is_controllable("ANTHROPIC_API_KEY")
    with pytest.raises(ValueError):
        coerce("ANTHROPIC_API_KEY", "sk-leak")


def test_toggle_coercion_normalises_truthy_and_falsey_forms():
    assert coerce("GOVERNANCE_ENABLED", True) == "true"
    assert coerce("GOVERNANCE_ENABLED", "on") == "true"
    assert coerce("GOVERNANCE_ENABLED", "1") == "true"
    assert coerce("GOVERNANCE_ENABLED", False) == "false"
    assert coerce("GOVERNANCE_ENABLED", "off") == "false"
    with pytest.raises(ValueError):
        coerce("GOVERNANCE_ENABLED", "maybe")


def test_choice_coercion_rejects_values_outside_the_option_list():
    assert coerce("BRAIN_PREFERENCE", "ollama") == "ollama"
    with pytest.raises(ValueError):
        coerce("BRAIN_PREFERENCE", "openai")


def test_number_coercion_enforces_declared_bounds():
    assert coerce("AGENT_MAX_STEPS", "12") == "12"
    with pytest.raises(ValueError):
        coerce("AGENT_MAX_STEPS", "0")
    with pytest.raises(ValueError):
        coerce("AGENT_MAX_STEPS", "not-a-number")


def test_runtime_choices_cover_every_registered_adapter_id():
    """A runtime an operator cannot pick from the dropdown is unreachable."""
    spec = get_control("RUNTIME_DEFAULT")
    values = {o.value for o in spec.options}
    assert {"internal_agent", "hermes", "e2b", "docker_agent"} <= values


# ── 3. Applying overrides has no side effects beyond the keys touched ─────────


@pytest.fixture
def clean_overrides():
    """Restore the process environment and the module's applied set."""
    watched = [c.key for c in all_controls()]
    before = {k: os.environ.get(k) for k in watched}
    applied_before = dict(control_overrides._applied)
    yield
    for key, value in before.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    # Restoring os.environ is not enough: the settings singleton still holds the
    # values the test applied, and every later test shares that object. Re-apply
    # an empty set so it is rebuilt from the restored environment.
    control_overrides._applied.clear()
    control_overrides._applied.update({k: v for k, v in before.items() if v is not None})
    control_overrides.apply_overrides({})
    control_overrides._applied.clear()
    control_overrides._applied.update(applied_before)


def test_apply_overrides_writes_only_catalogued_keys(clean_overrides):
    changed = control_overrides.apply_overrides(
        {"GOVERNANCE_ENABLED": "false", "ANTHROPIC_API_KEY": "sk-leak"}
    )
    assert "GOVERNANCE_ENABLED" in changed
    assert os.environ["GOVERNANCE_ENABLED"] == "false"
    assert "ANTHROPIC_API_KEY" not in changed
    assert os.environ.get("ANTHROPIC_API_KEY") != "sk-leak"


def test_clearing_an_override_restores_the_startup_environment(clean_overrides):
    key = "GOVERNANCE_ENABLED"
    baseline = control_overrides._BASE_ENV.get(key)

    control_overrides.apply_overrides({key: "false"})
    assert os.environ[key] == "false"

    control_overrides.apply_overrides({})
    assert os.environ.get(key) == baseline


def test_apply_overrides_refreshes_the_settings_singleton(clean_overrides):
    from packages.config import settings

    control_overrides.apply_overrides({"GOVERNANCE_ENABLED": "false"})
    assert settings.governance_enabled is False

    control_overrides.apply_overrides({"GOVERNANCE_ENABLED": "true"})
    assert settings.governance_enabled is True


def test_model_auto_heal_override_takes_effect(clean_overrides):
    from packages.ai import model_retirement
    from packages.config import settings

    control_overrides.apply_overrides({"MODEL_AUTO_HEAL_ENABLED": "false"})
    assert settings.model_auto_heal_enabled is False
    assert model_retirement.auto_heal_enabled() is False

    control_overrides.apply_overrides({"MODEL_AUTO_HEAL_ENABLED": "true"})
    assert model_retirement.auto_heal_enabled() is True


def test_settings_refresh_preserves_a_generated_jwt_secret(clean_overrides, monkeypatch):
    """Re-running Settings.__init__ mints a new random secret when SECRET_KEY is
    unset. Carrying the old one across is what stops an unrelated toggle save
    from invalidating every session."""
    from packages.config import settings

    monkeypatch.delenv("SECRET_KEY", raising=False)
    original = settings.jwt_secret
    assert original

    control_overrides.apply_overrides({"GOVERNANCE_ENABLED": "false"})
    assert settings.jwt_secret == original


def test_effective_value_follows_override_then_env_then_default(clean_overrides):
    spec = get_control("GOVERNANCE_ENABLED")

    assert control_overrides.effective_value(spec, {"GOVERNANCE_ENABLED": "false"}) == "false"
    assert control_overrides.value_source(spec, {"GOVERNANCE_ENABLED": "false"}) == "override"

    base = control_overrides._BASE_ENV.get(spec.key)
    expected = spec.default if base is None else base
    assert control_overrides.effective_value(spec, {}) == expected
    assert control_overrides.value_source(spec, {}) == ("default" if base is None else "environment")


def test_policy_updates_only_carry_the_keys_that_changed(clean_overrides):
    """A blanket policy rewrite would clobber the manager's own E2B promotion."""
    current = {
        "preferred_runtime_id": "e2b",
        "task_type_runtime_overrides": {"code_generation": "e2b"},
    }
    os.environ["RUNTIME_NEVER_PAID"] = "true"

    updates = control_overrides._policy_updates(["RUNTIME_NEVER_PAID"], current)

    assert updates == {"never_use_paid_providers": True}
    assert "preferred_runtime_id" not in updates
    assert "task_type_runtime_overrides" not in updates


def test_policy_updates_merge_task_type_overrides(clean_overrides):
    current = {"task_type_runtime_overrides": {"code_generation": "e2b"}}
    os.environ["RUNTIME_CODE_REVIEW"] = "hermes"

    updates = control_overrides._policy_updates(["RUNTIME_CODE_REVIEW"], current)

    assert updates["task_type_runtime_overrides"] == {
        "code_generation": "e2b",
        "code_review": "hermes",
    }


def test_clearing_a_task_type_route_drops_it_from_the_policy(clean_overrides):
    current = {"task_type_runtime_overrides": {"code_review": "hermes"}}
    os.environ.pop("RUNTIME_CODE_REVIEW", None)

    updates = control_overrides._policy_updates(["RUNTIME_CODE_REVIEW"], current)

    assert updates["task_type_runtime_overrides"] == {}


def test_restart_required_lists_only_non_live_controls():
    required = control_overrides._restart_required(
        ["GOVERNANCE_ENABLED", "AGENCY_CEO_ENABLED", "NOT_A_CONTROL"]
    )
    # GOVERNANCE_ENABLED is read through the settings singleton (live);
    # AGENCY_CEO_ENABLED is consumed when background services start (not live).
    assert required == {"AGENCY_CEO_ENABLED"}


# ── 4. The HTTP surface ───────────────────────────────────────────────────────
#
# Exercised against a standalone app rather than the full backend so the tests
# stay hermetic: the router only needs an auth dependency and a settings store,
# and both are supplied here.


@pytest.fixture
def controls_app(monkeypatch, clean_overrides):
    """A minimal app mounting the controls router over an in-memory store."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.platform_controls_router import build_platform_controls_router

    stored: dict[str, str] = {}

    async def fake_load() -> dict[str, str]:
        return dict(stored)

    async def fake_save(updates, actor="admin", *, clear=None):
        stored.update(updates)
        for key in clear or ():
            stored.pop(key, None)

    monkeypatch.setattr(control_overrides, "read_overrides", fake_load)
    monkeypatch.setattr(control_overrides, "load_overrides", fake_load)
    monkeypatch.setattr(control_overrides, "save_overrides", fake_save)

    role = {"value": "admin"}

    async def fake_user():
        return {"email": "ops@example.com", "role": role["value"]}

    app = FastAPI()
    app.include_router(build_platform_controls_router(fake_user))
    with TestClient(app) as test_client:
        yield test_client, role, stored


def test_get_returns_the_grouped_catalogue_with_values(controls_app):
    test_client, _role, _stored = controls_app

    response = test_client.get("/api/admin/platform-controls")

    assert response.status_code == 200
    body = response.json()
    assert body["control_count"] == len(all_controls())
    assert body["groups"], "no groups rendered"
    first = body["groups"][0]["controls"][0]
    assert {"key", "label", "kind", "value", "source", "live"} <= set(first)


def test_non_admin_is_refused(controls_app):
    test_client, role, _stored = controls_app
    role["value"] = "user"

    assert test_client.get("/api/admin/platform-controls").status_code == 403
    assert (
        test_client.put(
            "/api/admin/platform-controls", json={"updates": {"GOVERNANCE_ENABLED": False}}
        ).status_code
        == 403
    )


def test_put_persists_applies_and_reports_the_change(controls_app):
    test_client, _role, stored = controls_app

    response = test_client.put(
        "/api/admin/platform-controls",
        json={"updates": {"GOVERNANCE_ENABLED": False, "AGENT_MAX_STEPS": 15}},
    )

    assert response.status_code == 200
    body = response.json()
    assert stored["GOVERNANCE_ENABLED"] == "false"
    assert stored["AGENT_MAX_STEPS"] == "15"
    assert os.environ["GOVERNANCE_ENABLED"] == "false"
    assert "GOVERNANCE_ENABLED" in body["changed"]
    # The response carries a fresh snapshot so the UI re-renders from the truth.
    assert body["groups"]


def test_put_rejects_the_whole_batch_when_one_field_is_invalid(controls_app):
    test_client, _role, stored = controls_app

    response = test_client.put(
        "/api/admin/platform-controls",
        json={"updates": {"GOVERNANCE_ENABLED": False, "BRAIN_PREFERENCE": "openai"}},
    )

    assert response.status_code == 400
    assert stored == {}, "a rejected batch must not half-apply"


def test_put_refuses_a_key_outside_the_catalogue(controls_app):
    test_client, _role, stored = controls_app

    response = test_client.put(
        "/api/admin/platform-controls", json={"updates": {"ANTHROPIC_API_KEY": "sk-leak"}}
    )

    assert response.status_code == 400
    assert stored == {}


def test_put_with_no_updates_is_a_bad_request(controls_app):
    test_client, _role, _stored = controls_app
    assert test_client.put("/api/admin/platform-controls", json={"updates": {}}).status_code == 400


def test_delete_reverts_a_control_to_the_environment(controls_app):
    test_client, _role, stored = controls_app
    test_client.put(
        "/api/admin/platform-controls", json={"updates": {"GOVERNANCE_ENABLED": False}}
    )
    assert stored["GOVERNANCE_ENABLED"] == "false"

    response = test_client.delete("/api/admin/platform-controls/GOVERNANCE_ENABLED")

    assert response.status_code == 200
    assert "GOVERNANCE_ENABLED" not in stored
    assert os.environ.get("GOVERNANCE_ENABLED") == control_overrides._BASE_ENV.get(
        "GOVERNANCE_ENABLED"
    )


def test_delete_of_an_unknown_key_is_a_404(controls_app):
    test_client, _role, _stored = controls_app
    assert test_client.delete("/api/admin/platform-controls/ANTHROPIC_API_KEY").status_code == 404


# ── 5. The routes are actually mounted on the real app ────────────────────────


def test_routes_are_mounted_on_the_backend_app():
    """Guards two ways this can silently not work.

    FastAPI defers router expansion, so the endpoints do not appear as plain
    entries in ``app.routes`` — inspecting that list suggests the router was
    never included when it was. And ``backend.server`` ends with an SPA
    catch-all (``/{full_path:path}``) that would answer an unmounted API path
    with the frontend instead of a 404, hiding the mistake.

    Driving real requests is the only check that distinguishes those cases: an
    unauthenticated call must be refused (route exists, auth applies), while a
    neighbouring path that was never registered must still 404.
    """
    from fastapi.testclient import TestClient

    import backend.server as backend_server

    # No context manager: the lifespan needs a database, and route resolution
    # does not.
    http = TestClient(backend_server.app, raise_server_exceptions=False)

    assert http.get("/api/admin/platform-controls").status_code == 401
    assert http.put("/api/admin/platform-controls", json={"updates": {}}).status_code == 401
    assert http.delete("/api/admin/platform-controls/GOVERNANCE_ENABLED").status_code == 401
    assert http.get("/api/admin/platform-controls-not-a-route").status_code == 404


def test_ceo_triage_flags_are_live_admin_controls(clean_overrides):
    # Operator asked for autonomy flags in the admin panel, not only in Render.
    from packages.config import settings

    for key in ("AGENCY_AUTO_TRIAGE", "AGENCY_AUTO_TRIAGE_EVERY_POLLS", "AGENCY_GATE_OUTWARD_FACING"):
        assert get_control(key) is not None, key
        assert get_control(key).live, key

    control_overrides.apply_overrides({"AGENCY_AUTO_TRIAGE": "false", "AGENCY_AUTO_TRIAGE_EVERY_POLLS": "12"})
    assert settings.is_agency_auto_triage_enabled is False
    assert settings.agency_auto_triage_every_polls == 12

    control_overrides.apply_overrides({"AGENCY_GATE_OUTWARD_FACING": "false"})
    from tasks.service import _gate_outward_facing_enabled
    assert _gate_outward_facing_enabled() is False


def test_portfolio_intake_controls_are_live(clean_overrides):
    from packages.config import settings

    for key in ("PORTFOLIO_AUTO_MATERIALIZE_EVERY_POLLS", "PORTFOLIO_MATERIALIZE_MAX"):
        assert get_control(key) is not None and get_control(key).live, key

    control_overrides.apply_overrides({"PORTFOLIO_MATERIALIZE_MAX": "7",
                                       "PORTFOLIO_AUTO_MATERIALIZE_EVERY_POLLS": "120"})
    assert settings.portfolio_materialize_max == 7
    assert settings.portfolio_auto_materialize_every_polls == 120


def test_deploy_catchup_switch_is_live_and_its_hook_stays_secret(clean_overrides, monkeypatch):
    from packages.config import deploy_settings

    assert get_control("DEPLOY_CATCHUP_ENABLED").live
    assert get_control("AGENCY_DEPLOY_HOOK_SECRET_URL") is None
    monkeypatch.delenv("DEPLOY_CATCHUP_ENABLED", raising=False)
    assert deploy_settings.deploy_catchup_enabled() is True
    control_overrides.apply_overrides({"DEPLOY_CATCHUP_ENABLED": "false"})
    assert deploy_settings.deploy_catchup_enabled() is False


def test_waiting_for_tasks_before_a_deploy_is_a_live_choice(clean_overrides, monkeypatch):
    from packages.config import deploy_settings

    for key in ("DEPLOY_WAIT_FOR_TASKS", "DEPLOY_MAX_WAIT_MINUTES"):
        assert get_control(key).live
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENCY_DEPLOY_HOOK_SECRET_URL", "https://hook.test/x")
    assert (deploy_settings.deploys_when_quiet(), deploy_settings.deploy_max_wait_minutes()) == (False, 60)
    control_overrides.apply_overrides({"DEPLOY_WAIT_FOR_TASKS": "true", "DEPLOY_MAX_WAIT_MINUTES": "15"})
    assert (deploy_settings.deploys_when_quiet(), deploy_settings.deploy_max_wait_minutes()) == (True, 15)
    monkeypatch.delenv("AGENCY_DEPLOY_HOOK_SECRET_URL")
    assert deploy_settings.deploys_when_quiet() is False  # without the hook the host still decides


def test_trend_approval_toggle_is_live(clean_overrides):
    from packages.config import settings

    assert get_control("AGENCY_TRIAGE_APPROVE_TRENDS").live
    control_overrides.apply_overrides({"AGENCY_TRIAGE_APPROVE_TRENDS": "false"})
    assert settings.is_triage_approve_trends_enabled is False


# ── AI gateway hardening controls are live and take effect ────────────────────

_GATEWAY_KEYS = (
    "GATEWAY_MAX_REQUEST_BYTES",
    "GATEWAY_SECURITY_HEADERS_ENABLED",
    "GATEWAY_TOKENS_PER_MINUTE",
    "GATEWAY_TOKENS_PER_DAY",
    "GATEWAY_PROMPT_POLICY_ENABLED",
    "GATEWAY_SANITIZER_MODE",
    "GATEWAY_USAGE_METRICS_ENABLED",
    "GATEWAY_UPSTREAM_RETRIES",
    "GATEWAY_PROXY_CACHE_ENABLED",
)


def test_gateway_controls_are_registered_live_and_default_to_todays_behaviour():
    for key in _GATEWAY_KEYS:
        spec = get_control(key)
        assert spec is not None and spec.live and spec.group == "gateway", key
    assert get_control("GATEWAY_PROMPT_POLICY_FILE") is None, "a file path is deploy wiring, env-only"
    defaults = {k: get_control(k).default for k in _GATEWAY_KEYS}
    assert defaults["GATEWAY_SECURITY_HEADERS_ENABLED"] == "true"
    assert defaults["GATEWAY_SANITIZER_MODE"] == "off"
    assert defaults["GATEWAY_PROXY_CACHE_ENABLED"] == "false"
    assert {k for k, v in defaults.items() if v == "0"} == {
        "GATEWAY_MAX_REQUEST_BYTES", "GATEWAY_TOKENS_PER_MINUTE",
        "GATEWAY_TOKENS_PER_DAY", "GATEWAY_UPSTREAM_RETRIES",
    }


def test_gateway_override_takes_effect_at_call_time(clean_overrides, monkeypatch):
    from packages.gateway import config as gw

    for key in _GATEWAY_KEYS:
        monkeypatch.delenv(key, raising=False)
    assert (gw.max_request_bytes(), gw.tokens_per_minute(), gw.upstream_retries()) == (0, 0, 0)
    assert gw.security_headers_enabled() is True
    assert gw.sanitizer_mode() == "off"

    control_overrides.apply_overrides({
        "GATEWAY_MAX_REQUEST_BYTES": "2048",
        "GATEWAY_TOKENS_PER_MINUTE": "500",
        "GATEWAY_TOKENS_PER_DAY": "9000",
        "GATEWAY_UPSTREAM_RETRIES": "2",
        "GATEWAY_SECURITY_HEADERS_ENABLED": "false",
        "GATEWAY_PROMPT_POLICY_ENABLED": "true",
        "GATEWAY_USAGE_METRICS_ENABLED": "true",
        "GATEWAY_PROXY_CACHE_ENABLED": "true",
        "GATEWAY_SANITIZER_MODE": "secrets_and_pii",
    })

    assert gw.max_request_bytes() == 2048
    assert gw.tokens_per_minute() == 500 and gw.tokens_per_day() == 9000
    assert gw.upstream_retries() == 2
    assert gw.security_headers_enabled() is False
    assert gw.prompt_policy_enabled() is True
    assert gw.usage_metrics_enabled() is True
    assert gw.proxy_cache_enabled() is True
    assert gw.sanitizer_mode() == "secrets_and_pii"


def test_gateway_sanitizer_mode_rejects_values_outside_the_options():
    assert coerce("GATEWAY_SANITIZER_MODE", "pii") == "pii"
    with pytest.raises(ValueError):
        coerce("GATEWAY_SANITIZER_MODE", "everything")
    with pytest.raises(ValueError):
        coerce("GATEWAY_UPSTREAM_RETRIES", "11")


def test_session_grant_controls_are_live_and_take_effect(clean_overrides):
    from packages.config import settings

    for key in ("GOVERNANCE_SESSION_GRANTS_ENABLED", "GOVERNANCE_GRANT_TTL_S"):
        assert get_control(key).live is True

    control_overrides.apply_overrides(
        {"GOVERNANCE_SESSION_GRANTS_ENABLED": "false", "GOVERNANCE_GRANT_TTL_S": "120"}
    )
    assert settings.governance_session_grants_enabled is False
    assert settings.governance_grant_ttl_s == 120

    control_overrides.apply_overrides({})
    assert settings.governance_session_grants_enabled is True
    assert settings.governance_grant_ttl_s == 3600


def test_agent_evidence_controls_are_live_and_take_effect(clean_overrides):
    from agent import empirical_verify, ui_evidence
    from packages.config import settings

    for key in ("AGENT_EMPIRICAL_VERIFY", "AGENT_EMPIRICAL_VERIFY_TIMEOUT", "AGENT_UI_EVIDENCE"):
        assert get_control(key).live is True
    assert empirical_verify.enabled() and ui_evidence.enabled()
    assert empirical_verify.timeout_s() == 120

    control_overrides.apply_overrides({
        "AGENT_EMPIRICAL_VERIFY": "false", "AGENT_EMPIRICAL_VERIFY_TIMEOUT": "300", "AGENT_UI_EVIDENCE": "false",
    })
    assert settings.agent_empirical_verify is False and empirical_verify.enabled() is False
    assert empirical_verify.timeout_s() == 300
    assert ui_evidence.enabled() is False

    control_overrides.apply_overrides({})
    assert empirical_verify.enabled() and ui_evidence.enabled()


def test_verification_policy_control_is_live_and_takes_effect(clean_overrides):
    from packages.config import settings
    from tasks import verification

    control = get_control("VERIFICATION_POLICY_ENFORCED")
    assert control.live is True
    assert verification.evidence_policy_enforced() is True

    control_overrides.apply_overrides({"VERIFICATION_POLICY_ENFORCED": "false"})
    assert settings.verification_policy_enforced is False
    assert verification.evidence_policy_enforced() is False

    control_overrides.apply_overrides({})
    assert verification.evidence_policy_enforced() is True


def test_task_slots_per_provider_is_a_live_control(clean_overrides):
    from packages.config import settings

    spec = get_control("TASK_SLOTS_PER_PROVIDER")
    assert spec is not None and spec.live
    control_overrides.apply_overrides({"TASK_SLOTS_PER_PROVIDER": "3"})
    assert settings.task_slots_per_provider == 3
    control_overrides.apply_overrides({"TASK_SLOTS_PER_PROVIDER": "0"})
    assert settings.task_slots_per_provider == 0


def test_harness_spec_controls_are_live_and_default_on(clean_overrides, tmp_path, monkeypatch):
    import agent.harness_spec as spec_mod

    for key in ("HARNESS_SPEC_ENABLED", "HARNESS_SPEC_AUTO_REFINE", "HARNESS_SPEC_MIN_HITS",
                "HARNESS_SPEC_MAX_ENTRIES", "HARNESS_SPEC_MAX_CHARS"):
        spec = get_control(key)
        assert spec is not None and spec.live, key
    assert get_control("HARNESS_SPEC_AUTO_REFINE").default == "true"

    monkeypatch.delenv("HARNESS_SPEC_AUTO_REFINE", raising=False)
    lesson = [{"signature": "s1", "hits": 3, "lesson": "x", "phase": "execute"}]
    control_overrides.apply_overrides({"HARNESS_SPEC_AUTO_REFINE": "false"})
    assert spec_mod.refine(tmp_path, lessons=lesson) == []
    control_overrides.apply_overrides({"HARNESS_SPEC_AUTO_REFINE": "true"})
    assert len(spec_mod.refine(tmp_path, lessons=lesson)) == 1


def test_durable_run_controls_are_live_and_overrides_take_effect(clean_overrides):
    from packages.config import runs_settings
    from packages.runs import operations

    keys = ("RUNS_LEDGER_ENABLED", "RUNS_RECOVERY_ENABLED", "RUNS_LEASE_TTL_SEC",
            "RUNS_LEASE_RENEW_SEC", "RUNS_OP_SKEW_SEC")
    for key in keys:
        assert get_control(key).live is True
        os.environ.pop(key, None)
    # Defaults keep today's behaviour: record only, no recovery.
    assert operations.ledger_enabled() is True and runs_settings.runs_recovery_enabled() is False
    assert (runs_settings.lease_ttl_s(), runs_settings.lease_renew_s(), runs_settings.op_skew_s()) == (600, 60, 30)

    control_overrides.apply_overrides({
        "RUNS_LEDGER_ENABLED": "false", "RUNS_RECOVERY_ENABLED": "true",
        "RUNS_LEASE_TTL_SEC": "300", "RUNS_LEASE_RENEW_SEC": "60", "RUNS_OP_SKEW_SEC": "5",
    })
    assert operations.ledger_enabled() is False and runs_settings.runs_recovery_enabled() is True
    assert (runs_settings.lease_ttl_s(), runs_settings.lease_renew_s(), runs_settings.op_skew_s()) == (300, 60, 5)

    # Renewal can never be slower than a third of the TTL.
    control_overrides.apply_overrides({"RUNS_LEASE_TTL_SEC": "30", "RUNS_LEASE_RENEW_SEC": "600"})
    assert runs_settings.lease_renew_s() == 10
    with pytest.raises(ValueError):
        coerce("RUNS_LEASE_TTL_SEC", "5")


def test_phase2_run_recovery_controls_are_live_and_overrides_take_effect(clean_overrides):
    from packages.config import runs_settings

    keys = ("RUNS_MAX_ATTEMPTS", "RUNS_RETRY_BACKOFF_BASE_SEC", "RUNS_RECOVERY_TICK_SEC")
    for key in keys:
        assert get_control(key).live is True
        os.environ.pop(key, None)
    assert (runs_settings.max_attempts(), runs_settings.retry_backoff_base_s(),
            runs_settings.recovery_tick_s()) == (3, 10, 30)
    control_overrides.apply_overrides({
        "RUNS_MAX_ATTEMPTS": "5", "RUNS_RETRY_BACKOFF_BASE_SEC": "0", "RUNS_RECOVERY_TICK_SEC": "60",
    })
    assert (runs_settings.max_attempts(), runs_settings.retry_backoff_base_s(),
            runs_settings.recovery_tick_s()) == (5, 0, 60)
    with pytest.raises(ValueError):
        coerce("RUNS_MAX_ATTEMPTS", "0")
def test_agent_replay_guard_control_is_live_and_override_takes_effect(clean_overrides):
    from packages.config import runs_settings

    assert get_control("AGENT_REPLAY_GUARD_ENABLED").live is True
    os.environ.pop("AGENT_REPLAY_GUARD_ENABLED", None)
    assert runs_settings.replay_guard_enabled() is False  # default keeps today's behaviour
    control_overrides.apply_overrides({"AGENT_REPLAY_GUARD_ENABLED": "true"})
    assert runs_settings.replay_guard_enabled() is True




def test_phase4_composer_controls_are_live_and_overrides_take_effect(clean_overrides):
    from packages.config import runs_settings

    keys = ("RUNS_MAX_CHILDREN", "RUNS_MAX_DEPTH", "RUNS_MAX_PARALLEL")
    for key in keys:
        assert get_control(key).live is True
        os.environ.pop(key, None)
    assert (runs_settings.max_children(), runs_settings.max_depth(),
            runs_settings.max_parallel()) == (16, 4, 4)
    control_overrides.apply_overrides({
        "RUNS_MAX_CHILDREN": "3", "RUNS_MAX_DEPTH": "2", "RUNS_MAX_PARALLEL": "8",
    })
    assert (runs_settings.max_children(), runs_settings.max_depth(),
            runs_settings.max_parallel()) == (3, 2, 8)
    for key in keys:
        with pytest.raises(ValueError):
            coerce(key, "0")


def test_provider_funds_quarantine_override_takes_effect(clean_overrides, monkeypatch):
    """PROVIDER_FUNDS_QUARANTINE_HOURS is read at call time, so an override lands live."""
    from packages.llm import quarantine

    # Pin the startup value: the real one may be blank, invalid or out of range.
    monkeypatch.setitem(control_overrides._BASE_ENV, "PROVIDER_FUNDS_QUARANTINE_HOURS", "12")
    control_overrides.apply_overrides({"PROVIDER_FUNDS_QUARANTINE_HOURS": "6"})
    assert quarantine.quarantine_seconds() == 6 * 3600.0

    control_overrides.apply_overrides({"PROVIDER_FUNDS_QUARANTINE_HOURS": "0"})
    assert quarantine.quarantine_seconds() == 0.0

    control_overrides.apply_overrides({})
    assert quarantine.quarantine_seconds() == 12 * 3600.0


def test_phase5_run_controls_are_live_and_overrides_take_effect(clean_overrides):
    from packages.config import runs_settings

    for key in ("RUNS_DURABLE_APPROVALS", "RUNS_ARTIFACT_MAX_BYTES"):
        assert get_control(key).live is True
        os.environ.pop(key, None)
    assert runs_settings.durable_approvals_enabled() is True
    assert runs_settings.artifact_max_bytes() == 1_048_576
    control_overrides.apply_overrides({
        "RUNS_DURABLE_APPROVALS": "false", "RUNS_ARTIFACT_MAX_BYTES": "2048"})
    assert runs_settings.durable_approvals_enabled() is False
    assert runs_settings.artifact_max_bytes() == 2048
    with pytest.raises(ValueError):
        coerce("RUNS_ARTIFACT_MAX_BYTES", "10")


def test_orchestrator_queue_durable_control_is_live_and_override_takes_effect(clean_overrides):
    from packages.config import runs_settings

    spec = get_control("ORCHESTRATOR_QUEUE_DURABLE")
    # On by default since the issue #2036 findings were fixed and verified (PR #2075).
    assert spec is not None and spec.live is True and spec.default == "true"
    os.environ.pop("ORCHESTRATOR_QUEUE_DURABLE", None)
    assert runs_settings.orchestrator_queue_durable() is True
    control_overrides.apply_overrides({"ORCHESTRATOR_QUEUE_DURABLE": "false"})
    assert runs_settings.orchestrator_queue_durable() is False
    control_overrides.apply_overrides({"ORCHESTRATOR_QUEUE_DURABLE": "true"})
    assert runs_settings.orchestrator_queue_durable() is True
    control_overrides.apply_overrides({"ORCHESTRATOR_QUEUE_DURABLE": "false"})
    assert runs_settings.orchestrator_queue_durable() is False


def test_cost_attribution_label_control_is_live_and_override_takes_effect(clean_overrides):
    """COST_ATTRIBUTION_LABEL is read per recorded call, so an override labels the next one."""
    import packages.ai.cost_tracker as ct
    from packages.config import cost_settings

    spec = get_control("COST_ATTRIBUTION_LABEL")
    assert spec is not None and spec.live is True and spec.default == ""
    os.environ.pop("COST_ATTRIBUTION_LABEL", None)
    assert cost_settings.default_cost_label() is None  # unset: no label, unchanged output
    ct.clear_stats()
    try:
        ct.record_usage("gemma4:9b", prompt_tokens=10)
        assert "by_label" not in ct.get_stats()
        control_overrides.apply_overrides({"COST_ATTRIBUTION_LABEL": "billing-a"})
        assert cost_settings.default_cost_label() == "billing-a"
        ct.record_usage("gemma4:9b", prompt_tokens=10)
        assert ct.get_stats()["by_label"] == {
            "billing-a": {"calls": 1, "total_tokens": 10, "estimated_cost_usd": 0.0},
        }
        assert ct.get_stats(label="billing-a")["totals"]["calls"] == 1
    finally:
        ct.clear_stats()


def test_free_plan_defaults_match_their_code_readers(monkeypatch):
    """The catalogue default is what the code uses when nothing overrides it (2026-11-27).

    Render's free plan includes 5 GB of outbound bandwidth a month and the workspace
    was suspended at 6.9 GB, so the calm values are the defaults, in the catalogue and
    in the code that reads them.
    """
    from tasks.dispatcher import TaskDispatcher

    monkeypatch.delenv("TASK_DISPATCH_CONCURRENCY", raising=False)
    spec = get_control("TASK_DISPATCH_CONCURRENCY")
    assert int(spec.default) == 1
    assert TaskDispatcher(workspace_root=".", store=object(), coordinator=object()).max_concurrency == 1

    src = open("services/background.py", encoding="utf-8").read()
    assert '_env_float("TREND_WATCH_POLL_SEC", 86400.0)' in src, "trend scans run once a day by default"


def test_privacy_mode_override_takes_effect(clean_overrides):
    from packages.ai import inference_policy
    from packages.config import inference_settings

    control_overrides.apply_overrides({"PROVIDER_PRIVACY_MODE": "local_only"})
    assert inference_settings.privacy_mode() == "local_only"
    assert not inference_policy.permits("groq", "https://api.groq.com/openai/v1")

    control_overrides.apply_overrides({"PROVIDER_PRIVACY_MODE": "local_first_free_cloud"})
    assert inference_policy.permits("groq", "https://api.groq.com/openai/v1")
    assert not inference_policy.permits("anthropic", "https://api.anthropic.com")


def test_local_model_concurrency_override_takes_effect(clean_overrides):
    from packages.config import inference_settings

    control_overrides.apply_overrides({"LOCAL_MODEL_MAX_CONCURRENCY": "5"})
    assert inference_settings.local_model_max_concurrency() == 5


def test_composition_worker_controls_are_registered_and_override_takes_effect(clean_overrides):
    from packages.config import runs_settings

    enabled = get_control("RUNS_COMPOSITION_WORKER_ENABLED")
    poll = get_control("RUNS_COMPOSITION_WORKER_POLL_SEC")
    assert enabled is not None and enabled.default == "false" and enabled.live is False
    assert poll is not None and poll.default == "5"
    os.environ.pop("RUNS_COMPOSITION_WORKER_ENABLED", None)
    assert runs_settings.composition_worker_enabled() is False
    control_overrides.apply_overrides({"RUNS_COMPOSITION_WORKER_ENABLED": "true",
                                       "RUNS_COMPOSITION_WORKER_POLL_SEC": "30"})
    assert runs_settings.composition_worker_enabled() is True
    assert runs_settings.composition_worker_poll_s() == 30


def test_max_explore_calls_is_live_and_bounds_the_step_loop(clean_overrides, monkeypatch):
    """A local brain spent ~40 minutes per step on 15 inspection calls; operators can lower it."""
    from agent.loop import _max_explore_calls
    from packages.config import settings

    # Pin both the live environment and the startup snapshot: this test is
    # about the catalogue default and live override, not the machine's shell.
    monkeypatch.setenv("AGENT_MAX_EXPLORE_CALLS", "15")
    monkeypatch.setitem(control_overrides._BASE_ENV, "AGENT_MAX_EXPLORE_CALLS", "15")
    control_overrides._refresh_settings_singleton()

    spec = get_control("AGENT_MAX_EXPLORE_CALLS")
    assert spec.live is True and spec.default == "15"
    assert _max_explore_calls() == 15

    control_overrides.apply_overrides({"AGENT_MAX_EXPLORE_CALLS": "5"})
    assert settings.agent_max_explore_calls == 5 and _max_explore_calls() == 5

    for raw, want in (("0", 1), ("999", 50), ("many", 15)):
        control_overrides.apply_overrides({"AGENT_MAX_EXPLORE_CALLS": raw})
        assert _max_explore_calls() == want

    control_overrides.apply_overrides({})
    assert _max_explore_calls() == 15


def test_altare_ops_controls_are_live_and_take_effect(clean_overrides, monkeypatch):
    from packages.config import settings

    # A refresh re-reads the environment, so the token has to live there.
    monkeypatch.setenv("AGENCY_ALTARE_TOKEN", "alt_test")
    for key in ("ALTARE_OPS_ENABLED", "ALTARE_OPS_INTERVAL_SECONDS"):
        assert get_control(key).live is True
    control_overrides.apply_overrides({"ALTARE_OPS_ENABLED": "true", "ALTARE_OPS_INTERVAL_SECONDS": "120"})
    assert settings.is_altare_ops_enabled is True
    assert settings.altare_ops_interval_seconds == 120
    control_overrides.apply_overrides({"ALTARE_OPS_ENABLED": "false"})
    assert settings.is_altare_ops_enabled is False


def test_agency_cycle_timeout_is_a_live_control(clean_overrides, monkeypatch):
    from agent.agency import _cycle_timeout_s

    monkeypatch.setenv("AGENCY_CYCLE_TIMEOUT_SEC", "900")
    monkeypatch.setitem(control_overrides._BASE_ENV, "AGENCY_CYCLE_TIMEOUT_SEC", "900")
    assert get_control("AGENCY_CYCLE_TIMEOUT_SEC").live
    for raw, seconds in (("1200", 1200), ("5", 60), ("99999", 3600), ("soon", 900)):
        control_overrides.apply_overrides({"AGENCY_CYCLE_TIMEOUT_SEC": raw})
        assert _cycle_timeout_s() == seconds


def test_agency_max_open_prs_is_a_live_control(clean_overrides, monkeypatch):
    from packages.config import settings

    monkeypatch.setenv("AGENCY_MAX_OPEN_PRS", "5")
    monkeypatch.setitem(control_overrides._BASE_ENV, "AGENCY_MAX_OPEN_PRS", "5")
    assert get_control("AGENCY_MAX_OPEN_PRS").live
    for raw, limit in (("8", 8), ("0", 0), ("99", 50), ("many", 5)):
        control_overrides.apply_overrides({"AGENCY_MAX_OPEN_PRS": raw})
        assert settings.agency_max_open_prs == limit
