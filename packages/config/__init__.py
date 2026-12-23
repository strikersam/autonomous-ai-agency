"""packages.config — single source of truth for all configuration.

Every module imports `from packages.config import settings`.
No module reads `os.environ` directly (except this one).
"""
import os

# Altare, which hosts the backend, refuses app variables named ALTARE*. The first
# names of the key and its backups (NAME_2 … NAME_10, NAME_S, NAME_POOL) still work
# on every other host, unless a new name is set.
_KEY_SUFFIXES = ("", *(f"_{n}" for n in range(2, 11)), "_S", "_POOL")
if not any(os.environ.get(f"AGENCY_ALTARE_API_KEY{s}") for s in _KEY_SUFFIXES):
    for _suffix in _KEY_SUFFIXES:
        if os.environ.get(f"ALTARE_API_KEY{_suffix}"):
            os.environ[f"AGENCY_ALTARE_API_KEY{_suffix}"] = os.environ[f"ALTARE_API_KEY{_suffix}"]

from packages.config.settings import settings  # noqa: E402 - reads the environment

__all__ = ["settings"]
