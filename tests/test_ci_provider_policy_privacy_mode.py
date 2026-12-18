"""tests/test_ci_provider_policy_privacy_mode.py — CI scripts honour PROVIDER_PRIVACY_MODE.

A paid call from GitHub Actions needs the stored allow_paid switch AND explicit_paid;
an unreachable backend falls back to env and still needs both.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_PATH = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "provider_policy.py"


@pytest.fixture
def pp():
    spec = importlib.util.spec_from_file_location("ci_provider_policy", _PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ci_provider_policy"] = mod
    spec.loader.exec_module(mod)
    mod.reset_cache()
    return mod


class _Resp:
    def __init__(self, data):
        self._b = json.dumps(data).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _serve(data):
    return patch("urllib.request.urlopen", return_value=_Resp(data))


def test_backend_effective_flag_wins(pp):
    with _serve({"allow_paid": True, "privacy_mode": "local_only", "allow_paid_effective": False}):
        assert pp.allow_paid() is False
        assert pp.privacy_mode() == "local_only"


def test_older_backend_needs_explicit_paid(pp):
    with _serve({"allow_paid": True}):
        assert pp.allow_paid() is False


@pytest.mark.parametrize("mode,expected", [("explicit_paid", True), ("local_only", False),
                                           ("", False), ("bogus", False)])
def test_env_fallback_needs_both(pp, monkeypatch, mode, expected):
    monkeypatch.setenv("PROVIDER_POLICY_ALLOW_PAID", "true")
    monkeypatch.setenv("PROVIDER_PRIVACY_MODE", mode)
    with patch("urllib.request.urlopen", side_effect=OSError("down")):
        assert pp.allow_paid() is expected


def test_a_non_http_backend_url_is_never_opened(pp, monkeypatch):
    """BACKEND_URL with file:// or a custom scheme falls back to env; urlopen is not called."""
    monkeypatch.setattr(pp, "BACKEND_URL", "file:///etc")
    monkeypatch.setenv("PROVIDER_POLICY_ALLOW_PAID", "true")
    monkeypatch.setenv("PROVIDER_PRIVACY_MODE", "explicit_paid")
    with _serve({"allow_paid_effective": False}) as opened:
        assert pp.allow_paid() is True  # the env fallback, not the served policy
        assert not opened.called
