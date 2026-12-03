"""Fail on a new ``CLAUDE.md §N`` reference that points at a section that does not exist.

The 2026-08 rules audit cut CLAUDE.md to sections 1-5. Older references such as
``CLAUDE.md §0`` or ``CLAUDE.md §14.5`` still sit in comments, docs and prompts, and read
as if they cite a rule. This is a ratchet: references that are already stale are listed in
``scripts/claude_md_refs_baseline.txt`` and are tolerated, a new one fails, and a baseline
entry that no longer occurs is reported so the list can shrink.

Idea from realfastAI/principles: a rule written in several places drifts silently.
"""
from __future__ import annotations

import pathlib
import re
import subprocess  # nosec B404 - fixed argv, no shell, used for `git ls-files` only
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
BASELINE = ROOT / "scripts" / "claude_md_refs_baseline.txt"
REF = re.compile(
    r"CLAUDE\.md`?\]?(?:\([^)]*\))?\s*(?:§|section\s+)(\d+(?:\.\d+)?)", re.IGNORECASE
)
HEADING = re.compile(r"^## (\d+)\.", re.MULTILINE)
SKIP_PREFIXES = (
    "graphify-out/", "docs/research/", "docs/plans/", "docs/intent/",
    ".claude/rules-archive/", ".claude/state/archive/", "node_modules/",
)
SKIP_FILES = frozenset({
    "CHANGELOG.md", "docs/changelog.md", "scripts/claude_md_refs_baseline.txt",
    # Their examples cite non-existent sections on purpose.
    "scripts/check_claude_md_refs.py", "tests/test_claude_md_refs.py",
})
TEXT_SUFFIXES = frozenset({".md", ".py", ".yml", ".yaml", ".mdc", ".txt"})


def valid_sections(claude_md: str) -> frozenset[str]:
    """Return the top-level section numbers CLAUDE.md actually has."""
    return frozenset(HEADING.findall(claude_md))


def stale_refs(files: dict[str, str], valid: frozenset[str]) -> set[tuple[str, str]]:
    """Return ``(path, "§N")`` for every reference in ``files`` that resolves to nothing.

    A dotted reference (``§14.5``) is stale because CLAUDE.md has no numbered subsections.
    Only the section's existence is checked, never whether its meaning still matches.
    """
    found: set[tuple[str, str]] = set()
    for path, text in files.items():
        for number in REF.findall(text):
            if number not in valid:
                found.add((path, f"§{number}"))
    return found


def read_baseline(path: pathlib.Path | None = None) -> set[tuple[str, str]]:
    """Parse ``path<TAB>§N`` lines; blank lines and ``#`` comments are ignored."""
    path = path or BASELINE
    entries: set[tuple[str, str]] = set()
    if not path.exists():
        return entries
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            file_part, _, ref = line.partition("\t")
            entries.add((file_part.strip(), ref.strip()))
    return entries


def tracked_text_files(root: pathlib.Path = ROOT) -> dict[str, str]:
    """Read every tracked text file outside the skipped historical paths."""
    # Fixed argv, list form, no shell (B603+B607). Bare nosec: bandit reads a
    # comma-separated list on a multi-line call unreliably.
    names = subprocess.run(  # nosec
        ["git", "ls-files"], cwd=root, check=True, capture_output=True, text=True
    ).stdout.splitlines()
    files: dict[str, str] = {}
    for name in names:
        if name in SKIP_FILES or name.startswith(SKIP_PREFIXES):
            continue
        if pathlib.PurePath(name).suffix not in TEXT_SUFFIXES:
            continue
        try:
            files[name] = (root / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    return files


def main() -> int:
    """Report new stale references; return 1 when there are any."""
    valid = valid_sections((ROOT / "CLAUDE.md").read_text(encoding="utf-8"))
    current = stale_refs(tracked_text_files(), valid)
    baseline = read_baseline()
    new = sorted(current - baseline)
    for path, ref in new:
        print(f"FAIL: {path} cites CLAUDE.md {ref}, which does not exist")
    for path, ref in sorted(baseline - current):
        print(f"NOTE: baseline entry no longer needed: {path} {ref}")
    if new:
        print(f"Valid sections: {', '.join('§' + s for s in sorted(valid, key=int))}")
        return 1
    print(f"CLAUDE.md REFS OK: {len(current)} known stale, none new")
    return 0


if __name__ == "__main__":
    sys.exit(main())
