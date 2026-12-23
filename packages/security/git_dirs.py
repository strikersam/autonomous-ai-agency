"""packages/security/git_dirs.py — keep agents out of git's own files.

The host runs git in the folders agents work in. ``.git/config`` and ``.git/hooks`` name
programs that git then starts, and in a worktree ``.git`` is a file that can point to a
folder of the agent's making. So writing there means running commands on the host.
"""
from __future__ import annotations

import re

# "git~1" is the short name Windows gives ".git"; Windows also drops dots and spaces at the
# end of a name, and what follows a colon names a stream of the same file.
_GIT_NAMES = frozenset({".git", "git~1"})
# Characters some filesystems ignore inside a name (git refuses these as well).
_IGNORED = re.compile("[\u200c-\u200f\u202a-\u202e\u206a-\u206f\ufeff]")


def names_git_dir(rel_path: str) -> bool:
    """True when any part of *rel_path* is git's own folder, at the top or in a nested repository."""
    parts = re.split(r"[/\\]", _IGNORED.sub("", str(rel_path)))
    return any(part.split(":")[0].rstrip(". ").lower() in _GIT_NAMES for part in parts)
