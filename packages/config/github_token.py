"""packages/config/github_token.py — the one place the GitHub token is read.

Three callers (the PR approval gate, the agency's issue fetch and the portfolio
refresh) each read the environment themselves, in different orders and without
normalising the value. Production 2026-12-05: every one of them got GitHub's
401 "Bad credentials". A value pasted into a dashboard with a trailing space,
newline or surrounding quotes is sent verbatim and refused exactly that way.
"""
from __future__ import annotations

import os

# GH_PAT is the repo's GitHub credential (CLAUDE.md rule 42); the rest are
# accepted for deploys that set the conventional names instead.
TOKEN_ENV_NAMES: tuple[str, ...] = ("GH_PAT", "GH_TOKEN", "GITHUB_TOKEN", "GITHUB_ACCESS_TOKEN")


def normalise_token(raw: str | None) -> str:
    """Strip whitespace and one pair of surrounding quotes from a pasted token."""
    value = (raw or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1].strip()
    return value


def github_token() -> str:
    """The first non-empty GitHub token in ``TOKEN_ENV_NAMES``, normalised; ``""`` if none.

    Read at call time so a rotated secret is picked up without a restart.
    """
    for name in TOKEN_ENV_NAMES:
        value = normalise_token(os.environ.get(name))
        if value:
            return value
    return ""
