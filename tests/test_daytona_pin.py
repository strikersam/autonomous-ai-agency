"""The Daytona integration targets the 0.x SDK (2026-12-01).

Dependabot bumped ``daytona`` to 2.x on 2026-11-29. 2.x no longer exports
``CreateSandboxFromSnapshotParams`` from the package root, so ``open_daytona_sandbox``
raised ImportError on every call and each task that reached Daytona fell through to the
next provider. Porting to 2.x is its own change; until then the pin must hold.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _daytona_specs(name: str = "requirements.txt") -> list[str]:
    text = (ROOT / name).read_text(encoding="utf-8")
    return [ln.split("#", 1)[0].strip() for ln in text.splitlines()
            if re.match(r"\s*daytona\s*[<>=!~]", ln)]


# backend/requirements.txt is what Dockerfile.backend installs on Render. On
# 2026-12-05 it still pinned 2.x while requirements.txt held 0.x, so production
# failed every Daytona open with the ImportError the root pin was meant to stop.
@pytest.mark.parametrize("name", ["requirements.txt", "backend/requirements.txt"])
def test_requirements_keep_daytona_below_2(name: str) -> None:
    specs = _daytona_specs(name)
    assert specs, f"{name} must still list daytona"
    for spec in specs:
        assert "<1.0.0" in spec.replace(" ", ""), f"daytona must stay on 0.x until the integration is ported: {spec}"


def test_the_opener_still_imports_from_the_package_root() -> None:
    """If this import changes, the pin above can move with it, and not before."""
    src = (ROOT / "services" / "daytona_sandbox.py").read_text(encoding="utf-8")
    assert "from daytona import AsyncDaytona, CreateSandboxFromSnapshotParams, DaytonaConfig" in src


def test_dependabot_ignores_major_daytona_bumps() -> None:
    cfg = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    assert 'dependency-name: "daytona"' in cfg and "version-update:semver-major" in cfg
