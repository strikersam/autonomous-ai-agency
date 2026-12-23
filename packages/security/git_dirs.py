"""packages/security/git_dirs.py — keep agents out of git's own files.

The host runs git in the folders agents work in. ``.git/config`` and ``.git/hooks`` name
programs that git then starts, and in a worktree ``.git`` is a file that can point to a
folder of the agent's making. So writing there means running commands on the host.
"""
from __future__ import annotations

import os
import re

# "git~1" is the short name Windows gives ".git"; Windows also drops dots and spaces at the
# end of a name, and what follows a colon names a stream of the same file.
_GIT_NAMES = frozenset({".git", "git~1"})
# Characters some filesystems ignore inside a name (git refuses these as well).
_IGNORED = re.compile("[\u200c-\u200f\u202a-\u202e\u206a-\u206f\ufeff]")


def _parts(path: str) -> list[str]:
    """The names in *path* as every filesystem may read them."""
    return [part.split(":")[0].rstrip(". ").lower() for part in re.split(r"[/\\]", _IGNORED.sub("", path))]


def is_gits_own(root: str, rel_path: str) -> bool:
    """True when *rel_path* below *root* is one of git's own files, by its name or where a link leads.

    That is anything in a ``.git`` folder, at the top or in a nested repository, and a file
    named ``HEAD``: git takes any folder that has one, plus ``objects`` and ``refs``, for a
    repository and obeys the ``config`` next to it.
    """
    root = os.path.realpath(root)
    target = os.path.realpath(os.path.join(root, rel_path))
    names = [_parts(rel_path.removeprefix(root)), _parts(os.path.relpath(target, root))]
    if any(part in _GIT_NAMES for parts in names for part in parts):
        return True
    return any(parts[-1] == "head" for parts in names) and not os.path.isdir(target)
