"""Copy what an agent changed in its sandbox back to the task's folder on the host."""
from __future__ import annotations

import logging
import os
from typing import Any, Callable

log = logging.getLogger("qwen-proxy")

# A changed file larger than this is build output, not work: it stays in the sandbox.
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024


def _text(value: Any) -> str:
    return value.decode(errors="replace") if isinstance(value, bytes) else str(value or "")


async def _changed(session: Any, workdir: str) -> list[str]:
    """The changed and new files; NUL-separated by git, or it quotes any name with an umlaut."""
    if session._seeded:
        command = (f"git -C {workdir} ls-files --modified --others --exclude-standard -z "
                   "| tr '\\0' '\\n'")
    else:  # no baseline: everything is a change
        command = f"cd {workdir} && find . -type f -not -path './.git/*' -printf '%P\\n'"
    listed = await session._sandbox.commands.run(command, timeout=30)
    return sorted({line for line in _text(getattr(listed, "stdout", "")).splitlines() if line.strip()})


async def _too_big(session: Any, workdir: str, paths: list[str]) -> frozenset[str]:
    """The files of *paths* that would not fit the host's disk budget; empty when unknown."""
    if not paths:
        return frozenset()
    source = ("git ls-files --modified --others --exclude-standard -z" if session._seeded
              else "find . -type f -not -path './.git/*' -printf '%P\\0'")
    listed = await session._sandbox.commands.run(
        f"cd {workdir} && {source} | xargs -0 -r stat -c '%s %n' 2>/dev/null || true", timeout=30)
    sizes: dict[str, int] = {}
    for line in _text(getattr(listed, "stdout", "")).splitlines():
        size, _, name = line.partition(" ")
        if size.isdigit():
            sizes[name] = int(size)
    big, total = set(), 0
    for path in sorted(paths, key=lambda p: sizes.get(p, 0)):
        size = sizes.get(path, 0)
        if size > MAX_FILE_BYTES or total + size > MAX_TOTAL_BYTES:
            big.add(path)
        else:
            total += size
    return frozenset(big)


async def copy_back(
    session: Any, worktree_path: str, workdir: str, host_path_of: Callable[[str, str], str | None],
) -> list[str]:
    """Write each changed file to *worktree_path*; returns the paths written."""
    changed = await _changed(session, workdir)
    session.left_behind = await _too_big(session, workdir, changed)
    if session.left_behind:
        log.warning("Sandbox extract: too large, left in the sandbox: %s", sorted(session.left_behind)[:10])
    # The file list is sandbox output, i.e. model-influenced: every path must resolve
    # inside the worktree before the host writes it.
    root = os.path.realpath(worktree_path)
    written: list[str] = []
    for path in changed:
        if path in session.left_behind:
            continue
        host_path = host_path_of(root, path)
        if host_path is None:
            log.warning("E2B extract: refused path outside worktree or protected: %r", path)
            continue
        try:
            content = _text(await session._sandbox.files.read(os.path.join(workdir, path)))
            os.makedirs(os.path.dirname(host_path), exist_ok=True)
            with open(host_path, "w", encoding="utf-8") as handle:
                handle.write(content)
            written.append(path)
        except Exception as exc:  # noqa: BLE001 - one unreadable file must not lose the others
            log.debug("E2B extract: skip %s (%s)", path, exc)
            if session.required and not isinstance(exc, FileNotFoundError):
                await session._stop_if_lost(exc)
    log.info("E2B extract: %d changed files written back to %s", len(written), worktree_path)
    return written


def left_out(session: Any, changed: list[str]) -> list[str]:
    """The files of *changed* that stayed in the sandbox because of their size."""
    left = getattr(session, "left_behind", None) or ()
    return sorted({os.path.normpath(f) for f in changed} & set(left))


def too_large(files: list[str]) -> str:
    """What to tell the agent and the operator about *files* that stayed in the sandbox."""
    return (f"too large to deliver (over {MAX_FILE_BYTES // 2**20} MB each or {MAX_TOTAL_BYTES // 2**20} MB "
            f"together): {', '.join(files[:10])}. Leave them out of the change, make them smaller, "
            "or add them to .gitignore if they are build output.")
