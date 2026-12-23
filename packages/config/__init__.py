"""packages.config — single source of truth for all configuration.

Every module imports `from packages.config import settings`.
No module reads `os.environ` directly (except this one).
"""
import os

# Altare, which hosts the backend, refuses app variables named ALTARE*. The key's
# first name still works on every other host.
if not os.environ.get("AGENCY_ALTARE_API_KEY") and os.environ.get("ALTARE_API_KEY"):
    os.environ["AGENCY_ALTARE_API_KEY"] = os.environ["ALTARE_API_KEY"]

from packages.config.settings import settings  # noqa: E402 - reads the environment

__all__ = ["settings"]
