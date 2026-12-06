"""One normalised GitHub token for every caller (production 401 "Bad credentials", 2026-12-05)."""
from __future__ import annotations

import pytest

from packages.config import github_token as gt


@pytest.fixture(autouse=True)
def _no_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in gt.TOKEN_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("raw", [
    "ghp_abc", " ghp_abc ", "ghp_abc\n", '"ghp_abc"', "'ghp_abc'", ' "ghp_abc"\n',
])
def test_pasted_formatting_is_stripped(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("GH_PAT", raw)
    assert gt.github_token() == "ghp_abc"


def test_gh_pat_wins_and_blank_values_fall_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_second")
    monkeypatch.setenv("GH_PAT", "ghp_first")
    assert gt.github_token() == "ghp_first"
    monkeypatch.setenv("GH_PAT", "  \n")
    assert gt.github_token() == "ghp_second"


def test_no_token_is_empty() -> None:
    assert gt.github_token() == ""


def test_every_caller_uses_the_shared_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent import agency
    from agents import portfolio_intelligence
    from services import pr_approval_gate

    monkeypatch.setenv("GITHUB_TOKEN", "ghp_other")
    monkeypatch.setenv("GH_PAT", " ghp_pat\n")
    assert agency._gh_token() == "ghp_pat"
    assert pr_approval_gate._gh_token() == "ghp_pat"
    assert portfolio_intelligence._env_github_token() == "ghp_pat"
