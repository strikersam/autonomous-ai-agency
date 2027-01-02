"""R13 page-access benchmark keys, read from the environment at call time.

Rule 5: environment reads live in config modules only. These are benchmark-only
secrets (rule 6): env-only, never written to disk and never logged.
"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


@dataclass(frozen=True)
class PageAccessKeys:
    """Credentials for the R13 page-access benchmark backends."""

    exa_api_key: str = ""
    browser_use_api_key: str = ""
    hoody_ssh_host: str = ""
    hoody_ssh_key: str = ""
    hoody_ssh_host_key: str = ""


def load_page_access_keys() -> PageAccessKeys:
    """Read the R13 benchmark credentials from the environment."""
    return PageAccessKeys(
        exa_api_key=_env("EXA_API_KEY"),
        browser_use_api_key=_env("BROWSER_USE_API_KEY"),
        hoody_ssh_host=_env("HOODY_SSH_HOST"),
        hoody_ssh_key=_env("HOODY_SSH_KEY").replace("\\n", "\n"),
        hoody_ssh_host_key=_env("HOODY_SSH_HOST_KEY"),
    )
