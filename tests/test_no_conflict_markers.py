"""No tracked file may carry unresolved git conflict markers.

Regression for #1979, which committed a half-resolved merge into
scripts/local/Start-Local-Agency.cmd: the launcher ran ``<<<<<<< HEAD`` as a
command and then started PowerShell twice.
"""
from __future__ import annotations

import re
import subprocess  # nosec B404 - fixed argv, no shell, test helper only
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
# A start or end marker at column 0, followed by a space or end of line.
_MARKER = re.compile(r"^(<{7}|>{7})( |$)", re.M)


def _tracked_text_files() -> list[Path]:
    out = subprocess.run(  # nosec B603 B607 - fixed argv
        ["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, check=True
    ).stdout.decode()
    return [REPO_ROOT / p for p in out.split("\0") if p]


def test_no_tracked_file_has_conflict_markers() -> None:
    offenders = []
    for path in _tracked_text_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue  # binary, or deleted in the working tree
        if _MARKER.search(text):
            offenders.append(str(path.relative_to(REPO_ROOT)))
    assert offenders == [], f"unresolved conflict markers in: {offenders}"


def test_marker_pattern_ignores_lookalikes() -> None:
    assert _MARKER.search("<<<<<<< HEAD\n")
    assert _MARKER.search(">>>>>>> origin/master\n")
    assert not _MARKER.search("x <<<<<<< not at column 0\n")
    assert not _MARKER.search("<<<<<<<<<< ten chevrons\n")
