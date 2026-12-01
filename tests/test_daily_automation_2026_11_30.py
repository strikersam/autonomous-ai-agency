"""Regression tests for daily automation 2026-11-30.

Covers:
  1. emergent-anthropic provider no longer defaults to retired claude-sonnet-4-5-20250929
  2. claude-haiku-5-5 is in brain_config anthropic and aerolink candidate lists
  3. claude-sonnet-4-5 carries deprecation metadata in config/llm/models.yaml
  4. claude-haiku-5-5 appears in config/models.yaml anthropic and aerolink candidates
"""
from __future__ import annotations

import pathlib
import yaml


_ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_emergent_anthropic_default_not_deprecated() -> None:
    """The emergent-anthropic default must not be the retired claude-sonnet-4-5-20250929."""
    import packages.ai.router as router_mod

    source = pathlib.Path(router_mod.__file__).read_text()
    assert "claude-sonnet-4-5-20250929" not in source, (
        "claude-sonnet-4-5-20250929 retired 2026-11-30 and must not be a "
        "hardcoded default in router.py"
    )


def test_emergent_anthropic_default_is_current_model() -> None:
    """The emergent-anthropic default must be a current non-deprecated model."""
    import packages.ai.router as router_mod

    source = pathlib.Path(router_mod.__file__).read_text()
    assert 'or "claude-sonnet-5-5"' in source, (
        "emergent-anthropic fallback default should be claude-sonnet-5-5"
    )


def test_haiku_5_5_in_anthropic_candidates() -> None:
    """claude-haiku-5-5 must appear in brain_config anthropic candidates."""
    from packages.ai.brain_config import PROVIDER_CANDIDATES

    assert "claude-haiku-5-5" in PROVIDER_CANDIDATES.get("anthropic", []), (
        "claude-haiku-5-5 missing from brain_config anthropic candidate list"
    )


def test_haiku_5_5_in_aerolink_candidates() -> None:
    """claude-haiku-5-5 must appear in brain_config aerolink candidates."""
    from packages.ai.brain_config import PROVIDER_CANDIDATES

    assert "claude-haiku-5-5" in PROVIDER_CANDIDATES.get("aerolink", []), (
        "claude-haiku-5-5 missing from brain_config aerolink candidate list"
    )


def test_haiku_5_5_before_haiku_4_5_in_anthropic() -> None:
    """claude-haiku-5-5 must be ordered before claude-haiku-4-5-20251001 (cheaper alternative)."""
    from packages.ai.brain_config import PROVIDER_CANDIDATES

    anthropic = PROVIDER_CANDIDATES.get("anthropic", [])
    assert "claude-haiku-5-5" in anthropic, "claude-haiku-5-5 missing from anthropic candidates"
    assert "claude-haiku-4-5-20251001" in anthropic, (
        "claude-haiku-4-5-20251001 missing from anthropic candidates"
    )
    assert anthropic.index("claude-haiku-5-5") < anthropic.index("claude-haiku-4-5-20251001"), (
        "claude-haiku-5-5 should appear before claude-haiku-4-5-20251001 in anthropic candidates"
    )


def test_sonnet_4_5_deprecated_in_llm_models_yaml() -> None:
    """claude-sonnet-4-5 must carry deprecated:true and retire_on in config/llm/models.yaml."""
    models_path = _ROOT / "config" / "llm" / "models.yaml"
    data = yaml.safe_load(models_path.read_text())
    model = data.get("models", {}).get("claude-sonnet-4-5", {})
    assert model.get("deprecated") is True, (
        "claude-sonnet-4-5 should be marked deprecated:true in config/llm/models.yaml"
    )
    assert model.get("retire_on") == "2026-11-30", (
        "claude-sonnet-4-5 should have retire_on: '2026-11-30'"
    )
    assert model.get("successor") == "claude-sonnet-5-5", (
        "claude-sonnet-4-5 successor should be claude-sonnet-5-5"
    )


def test_haiku_5_5_in_models_yaml_anthropic() -> None:
    """claude-haiku-5-5 must appear in config/models.yaml anthropic candidates."""
    cfg_path = _ROOT / "config" / "models.yaml"
    data = yaml.safe_load(cfg_path.read_text())
    anthropic = data.get("providers", {}).get("anthropic", {}).get("candidates", [])
    assert "claude-haiku-5-5" in anthropic, (
        "claude-haiku-5-5 missing from config/models.yaml anthropic candidates"
    )


def test_haiku_5_5_in_models_yaml_aerolink() -> None:
    """claude-haiku-5-5 must appear in config/models.yaml aerolink candidates."""
    cfg_path = _ROOT / "config" / "models.yaml"
    data = yaml.safe_load(cfg_path.read_text())
    aerolink = data.get("providers", {}).get("aerolink", {}).get("candidates", [])
    assert "claude-haiku-5-5" in aerolink, (
        "claude-haiku-5-5 missing from config/models.yaml aerolink candidates"
    )


def test_backend_emergent_anthropic_default_not_retired() -> None:
    """backend/server.py must not default EMERGENT_ANTHROPIC_MODEL to the retired 4.5 id."""
    source = (_ROOT / "backend" / "server.py").read_text()
    assert "claude-sonnet-4-5-20250929" not in source, (
        "claude-sonnet-4-5-20250929 retired 2026-11-30; backend/server.py "
        "must not default EMERGENT_ANTHROPIC_MODEL to it"
    )
