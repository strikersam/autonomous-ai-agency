"""Copy what an agent changed in its sandbox back to the task's folder on the host."""
from __future__ import annotations

import logging
import os
import shlex
from typing import Any, Callable

log = logging.getLogger("qwen-proxy")

# A changed file larger than this is build output, not work: it stays in the sandbox.
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
_LIST = "/tmp/agency-changes"  # nosec B108 - inside the sandbox


def _text(value: Any) -> str:
    return value.decode(errors="replace") if isinstance(value, bytes) else str(value or "")


async def _git(session: Any, workdir: str, *commands: str) -> list[str]:
    """The file names these git commands print; raises when one fails, or "cannot tell" reads as "none".

    NUL-separated by git, or it quotes any name with an umlaut, and written to a file first,
    since a pipe hides git's exit code.
    """
    parts = " && ".join(
        f"git -C {workdir} {command}{'' if ' -z ' in command else ' -z'} >> {_LIST}" for command in commands)
    listed = await session._sandbox.commands.run(
        f"rm -f {_LIST} && {parts} && tr '\\0' '\\n' < {_LIST}", timeout=30)
    if getattr(listed, "exit_code", 0):
        raise RuntimeError(f"git could not list the changes: {_text(getattr(listed, 'stderr', '')).strip()[:200]}")
    return sorted({line for line in _text(getattr(listed, "stdout", "")).splitlines() if line.strip()})


async def _changed(session: Any, workdir: str) -> list[str]:
    """The changed and new files, those the agent committed in the sandbox included."""
    if session._seeded:
        if not session._base_sha:
            return await _git(session, workdir, "ls-files --modified --others --exclude-standard")
        return await _git(session, workdir, f"diff --name-only --no-renames --diff-filter=d {session._base_sha}",
                          "ls-files --others --exclude-standard")
    listed = await session._sandbox.commands.run(  # no baseline: everything is a change
        f"cd {workdir} && find . -type f -not -path './.git/*' -printf '%P\\n'", timeout=30)
    return sorted({line for line in _text(getattr(listed, "stdout", "")).splitlines() if line.strip()})


def _has_baseline(session: Any) -> bool:
    return bool(getattr(session, "_seeded", False) and getattr(session, "_base_sha", None))


async def created(session: Any) -> frozenset[str]:
    """The files in the sandbox that the source did not have; empty when unknown."""
    if not _has_baseline(session):
        return frozenset()
    from services.e2b_sandbox import SANDBOX_WORKDIR

    base = session._base_sha
    listed = await _git(session, SANDBOX_WORKDIR, f"diff --name-only --no-renames --diff-filter=A {base}",
                        "ls-files --others --exclude-standard")
    return frozenset(listed) - frozenset(await _git(session, SANDBOX_WORKDIR, f"ls-tree -r --name-only -z {base}"))


async def deleted(session: Any) -> frozenset[str]:
    """The files of the source that the agent has deleted in the sandbox; empty when unknown."""
    if not _has_baseline(session):
        return frozenset()
    from services.e2b_sandbox import SANDBOX_WORKDIR

    gone = await _git(
        session, SANDBOX_WORKDIR, f"diff --name-only --no-renames --diff-filter=D {session._base_sha}")
    # `git rm --cached` leaves the file, which git then calls both deleted and untracked.
    here = await _git(session, SANDBOX_WORKDIR, "ls-files --others") if gone else []
    return frozenset(gone) - frozenset(here)


async def absent(session: Any, paths: list[str]) -> set[str]:
    """Those of *paths* (as git names them) that are not in the sandbox; none when it has no baseline."""
    if not paths or not _has_baseline(session):
        return set()
    from services.e2b_sandbox import SANDBOX_WORKDIR

    names = " ".join(shlex.quote(path) for path in paths)
    listed = await session._sandbox.commands.run(
        f"cd {SANDBOX_WORKDIR} && for f in {names}; do [ -e \"$f\" ] || [ -L \"$f\" ] || printf '%s\\n' \"$f\"; done",
        timeout=30)
    if getattr(listed, "exit_code", 0):
        raise RuntimeError("the sandbox could not say which files exist")
    return set(_text(getattr(listed, "stdout", "")).splitlines())


async def _undone(session: Any, workdir: str, changed: list[str], gone: frozenset[str]) -> tuple[list[str], set[str]]:
    """Files written or removed here earlier that are no longer changed: ``(as in the source again, removed)``."""
    stale = set(getattr(session, "copied", None) or ()) - set(changed) - gone
    if not stale or not _has_baseline(session):
        return [], set()
    source = set(await _git(session, workdir, f"ls-tree -r --name-only -z {session._base_sha}"))
    return sorted(stale & source), stale - source


async def _too_big(session: Any, workdir: str, paths: list[str]) -> tuple[frozenset[str], set[str]]:
    """The files of *paths* that would not fit the host's disk budget, and the executable ones."""
    if not paths:
        return frozenset(), set()
    source = (f"cat {_LIST}" if session._seeded  # from _changed, just now
              else "find . -type f -not -path './.git/*' -printf '%P\\0'")
    listed = await session._sandbox.commands.run(
        f"cd {workdir} && {source} | xargs -0 -r stat -c '%s %a %n' 2>/dev/null || true", timeout=30)
    sizes: dict[str, int] = {}
    programs: set[str] = set()
    for line in _text(getattr(listed, "stdout", "")).splitlines():
        size, _, rest = line.partition(" ")
        mode, _, name = rest.partition(" ")
        if size.isdigit() and mode.isdigit():
            sizes[name] = int(size)
            if int(mode, 8) & 0o100:
                programs.add(name)
    big, total = set(), 0
    for path in sorted(paths, key=lambda p: sizes.get(p, 0)):
        size = sizes.get(path, 0)
        if size > MAX_FILE_BYTES or total + size > MAX_TOTAL_BYTES:
            big.add(path)
        else:
            total += size
    return frozenset(big), programs


def _remove(root: str, path: str) -> None:
    """Delete *path* from the host copy, and folders left empty; a link itself, never what it points to."""
    target = os.path.join(root, path)
    if os.path.islink(target) or os.path.isfile(target):
        os.unlink(target)
        folder = os.path.dirname(target)
        while folder != root and not os.listdir(folder):  # a file may take the folder's name next
            os.rmdir(folder)
            folder = os.path.dirname(folder)


async def _is_text(session: Any, full_path: str, content: str) -> bool:
    """False for a file that is not text: the sandbox hands those out damaged, as U+FFFD."""
    if "\0" in content or "\ufffd" not in content:
        return "\0" not in content
    # A text may hold that character itself: then it is there as often as it was read.
    counted = await session._sandbox.commands.run(
        f"LC_ALL=C grep -aoF \"$(printf '\\357\\277\\275')\" {shlex.quote(full_path)} | wc -l", timeout=30)
    return _text(getattr(counted, "stdout", "")).strip() == str(content.count("\ufffd"))


async def copy_back(
    session: Any, worktree_path: str, workdir: str, host_path_of: Callable[[str, str], str | None],
) -> list[str]:
    """Write each changed file to *worktree_path*; returns the paths written."""
    changed = await _changed(session, workdir)
    session.left_behind, programs = await _too_big(session, workdir, changed)
    gone = await deleted(session)
    restored, removed = await _undone(session, workdir, changed, gone)
    if session.left_behind:
        log.warning("Sandbox extract: too large, left in the sandbox: %s", sorted(session.left_behind)[:10])
    # The file list is sandbox output, i.e. model-influenced: every path must resolve
    # inside the worktree before the host writes it.
    root = os.path.realpath(worktree_path)
    written: list[str] = []
    for path in sorted(gone | removed):  # first: a new file may need the name of a deleted one
        if host_path_of(root, path) is not None:
            _remove(root, path)
    session.copied = (set(getattr(session, "copied", None) or ()) | set(changed) | gone) - removed
    for path in [*changed, *restored]:
        if path in session.left_behind:
            continue
        host_path = host_path_of(root, path)
        if host_path is None:
            log.warning("E2B extract: refused path outside worktree or protected: %r", path)
            continue
        try:
            content = _text(await session._sandbox.files.read(os.path.join(workdir, path)))
            if not await _is_text(session, os.path.join(workdir, path), content):
                log.warning("Sandbox extract: not text, left in the sandbox: %s", path)
                session.left_behind |= {path}
                continue
            is_new = not os.path.exists(host_path)
            os.makedirs(os.path.dirname(host_path), exist_ok=True)
            with open(host_path, "w", encoding="utf-8") as handle:
                handle.write(content)
            if is_new and path in programs:
                os.chmod(host_path, 0o755)  # nosec B103 - a script the project runs
            written.append(path)
        except Exception as exc:  # noqa: BLE001 - one unreadable file must not lose the others
            log.debug("E2B extract: skip %s (%s)", path, exc)
            if isinstance(exc, FileNotFoundError):
                continue
            if session.required:
                await session._stop_if_lost(exc)
            session.left_behind |= {path}
    log.info("E2B extract: %d changed files written back to %s", len(written), worktree_path)
    return written


def project_name(path: str) -> str:
    """*path* as git names it: ``./a.md`` and the sandbox's absolute path are ``a.md``."""
    from services.e2b_sandbox import SANDBOX_WORKDIR

    return os.path.normpath(path.removeprefix(f"{SANDBOX_WORKDIR}/"))


def left_out(session: Any, changed: list[str]) -> list[str]:
    """The files of *changed* that stayed in the sandbox because of their size or kind."""
    left = getattr(session, "left_behind", None) or ()
    return sorted({project_name(f) for f in changed} & set(left))


def too_large(files: list[str]) -> str:
    """What to tell the agent and the operator about *files* that stayed in the sandbox."""
    return (f"too large to deliver, or not text (over {MAX_FILE_BYTES // 2**20} MB each or {MAX_TOTAL_BYTES // 2**20} MB "
            f"together): {', '.join(files[:10])}. Leave them out of the change, make them smaller, "
            "or add them to .gitignore if they are build output.")
