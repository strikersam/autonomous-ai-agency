"""Report repo paths named in agent instruction files that do not exist.

Agents act on the paths in CLAUDE.md and AGENTS.md. A path that was renamed or
deleted sends the next agent hunting for a file that is gone (the staleness check
`ratchet lint` calls W103/W105). Only inline-code spans and markdown links that look
like a repo-relative file path are checked; URLs, globs, placeholders and bare
words are skipped so the report stays free of guesses.
"""
from __future__ import annotations

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
GUIDANCE = ("CLAUDE.md", "AGENTS.md", "agent/CLAUDE.md", "router/CLAUDE.md")
_SPAN = re.compile(r"`([^`\n]+)`|\]\(([^)\s]+)\)")
_PATH = re.compile(r"^[\w.][\w./-]*\.(?:py|md|yaml|yml|json|toml|sh|js|jsx|ts|tsx|mdc)$")


def candidate_paths(text: str) -> list[str]:
    """Return repo-relative file paths named in ``text``, in order, without repeats."""
    seen: list[str] = []
    for code, link in _SPAN.findall(text):
        raw = (code or link).split("#", 1)[0].removeprefix("./")
        if "://" in raw or "*" in raw or "<" in raw or "/" not in raw:
            continue
        if _PATH.match(raw) and raw not in seen:
            seen.append(raw)
    return seen


def missing_paths(name: str, root: pathlib.Path = ROOT) -> list[str]:
    """Paths named in ``name`` that exist neither under ``root`` nor beside the file."""
    file = root / name
    if not file.exists():
        return []
    return [
        p
        for p in candidate_paths(file.read_text(encoding="utf-8"))
        if not (root / p).exists() and not (file.parent / p).exists()
    ]


def main() -> int:
    """Print each stale path and return 1 when any is found."""
    bad = [(n, p) for n in GUIDANCE for p in missing_paths(n)]
    for name, path in bad:
        print(f"STALE: {name} names {path}, which does not exist")
    if bad:
        return 1
    print(f"GUIDANCE PATHS OK: {len(GUIDANCE)} files checked")
    return 0


if __name__ == "__main__":
    sys.exit(main())
