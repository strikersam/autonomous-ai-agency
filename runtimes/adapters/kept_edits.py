"""Keep the edits of a run that delivers nothing to a repository.

A task without auto-commit works in a private copy that is deleted when it ends, so its
edits were lost while the task showed DONE. They are now posted on the task as a diff.

The agent could write to the copy's own ``.git``, and a worktree shares the app's object
store. So the diff is made with a throwaway repository whose config is ours: nothing the
agent planted runs, and nothing is written outside a folder deleted at the end.
"""
from __future__ import annotations

import logging
import os
import posixpath
import re
import subprocess  # nosec B404 - fixed git argv, list form, no shell
import time
from dataclasses import dataclass
from pathlib import Path

from packages.runs.redaction import redact_text
from packages.task_dirs import TaskDir
from runtimes.adapters.workspace_baseline import is_excluded, is_protected

log = logging.getLogger("qwen-proxy")

MAX_COMMENTS = 3
CHUNK_CHARS = 9_000  # a task comment holds 10 000
_NAMES_SHOWN = 20
# A run that installs packages can add thousands of files, and each costs a git call.
MAX_FILES = 200
MAX_FILE_BYTES = 1024 * 1024
MAX_SECONDS = 30.0
MAX_LINE_CHARS = 2_000  # a longer line is generated, and slow to search for secrets
_NAME = r"(?:password|passwd|pwd|secret|token|api[_-]?key|private[_-]?key|credential)"
# Shapes the shared redactor leaves alone; group 1 is what gets masked.
_SECRETS = tuple(re.compile(pattern, re.MULTILINE) for pattern in (
    r"^[ +-]\s*(?:export\s+)?[A-Z0-9_]{0,40}(?:PASS|PASSWORD|PASSWD|PWD|SECRET|TOKEN|KEY|CREDENTIALS?)[A-Z0-9_]{0,40}"
    r"\s*[=:]\s*[\"']?([^\s\"']{4,})",
    rf"(?i:[\w-]{{0,40}}{_NAME}[\w-]{{0,40}})[\"']?\s*[=:]\s*[\"']([^\"'\n]{{4,}})[\"']",
    rf"(?i:[\w-]{{0,40}}{_NAME}[\w-]{{0,40}})\s*[=:]\s*(?=\S*\d)([^\s\"'(]{{6,}})(?!\S)",
    r"(?<![A-Za-z0-9])((?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{10,}|hf_[A-Za-z0-9]{16,}|AIza[A-Za-z0-9_-]{20,})",
))


@dataclass(frozen=True)
class StartPoint:
    """What a run starts from, read before the agent can change it."""

    commit: str
    objects: str  # the object store that holds the commit
    excludes: str  # the copy's own ignore rules


def _git(cwd: str, *args: str, private: str | None = None, stdin: bytes | None = None) -> bytes:
    """Run git; with *private*, through that throwaway repository and no config but its own."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if private:
        env |= {"GIT_DIR": private, "GIT_WORK_TREE": cwd, "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(  # nosec B603, B607 - fixed git argv, list form, no shell
        ["git", *args], cwd=cwd, env=env, input=stdin, check=True, capture_output=True, timeout=MAX_SECONDS,
    ).stdout


def start_point(path: str) -> StartPoint | None:
    """Where the run in *path* starts, or ``None`` when it has no commit."""
    try:
        commit = _git(path, "rev-parse", "HEAD").decode().strip()
        objects = os.path.join(path, os.fsdecode(_git(path, "rev-parse", "--git-path", "objects")).strip())
        rules = Path(path, os.fsdecode(_git(path, "rev-parse", "--git-path", "info/exclude")).strip())
        excludes = rules.read_text(encoding="utf-8", errors="replace") if rules.is_file() else ""
        return StartPoint(commit, os.path.realpath(objects), excludes)
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        log.warning("The edits of this task cannot be kept: %s", exc)
        return None


def really_deleted(path: str, start: StartPoint | None, names: list[str]) -> list[str]:
    """Those of *names* that were in the project at *start* and are gone now."""
    gone = [n for n in dict.fromkeys(names) if not os.path.lexists(os.path.join(path, n))]
    if start is None or not gone:
        return gone  # with no start to compare to, a missing file counts as deleted
    try:
        listed = _git(path, "ls-tree", "-r", "-z", "--name-only", start.commit, "--", *(f":(top,literal){n}" for n in gone))
    except (subprocess.SubprocessError, OSError) as exc:
        log.warning("Could not check the files a task deleted: %s", exc)
        return gone  # an unnoticed deletion would end the task as Done
    there = {os.fsdecode(name) for name in listed.split(b"\0")}
    return [n for n in gone if n in there]


def edit_comments(path: str, start: StartPoint | None, reported: list[str]) -> list[str]:
    """Task comments holding the diff since *start*; files that do not fit are named.

    *reported* are the files the run says it changed, named when git does not show them.
    """
    try:
        if start is None:
            raise OSError("the task folder has no starting commit")
        with TaskDir("llm-task-edits-") as private:
            kept, left_out = _collect(path, start, private, reported)
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        log.warning("Could not read the edits of a task: %s", exc)
        names = f": {_listed(reported)}" if reported else ""
        return [f"The edits of this run could not be read and are not kept{names}."]
    head = ("These edits are in no pull request, so they are kept here as a diff. "
            "Values that look like a secret are masked.")
    comments = [f"{head} Part {i} of {len(kept)}.\n\n{chunk}" for i, chunk in enumerate(kept, 1)]
    if left_out:
        comments.append("Edits not kept (too large, not text, protected, ignored by git or in a "
                        f"repository of their own): {_listed(left_out)}.")
    return comments


def _collect(path: str, start: StartPoint, private: str, reported: list[str]) -> tuple[list[str], list[str]]:
    """The diff in comment-sized chunks, and the names of the files left out of it."""
    until = time.monotonic() + MAX_SECONDS
    kind = "sha256" if len(start.commit) == 64 else "sha1"
    _git(private, "init", "-q", "--bare", f"--object-format={kind}", private)
    Path(private, "objects", "info", "alternates").write_text(start.objects + "\n", encoding="utf-8")
    Path(private, "HEAD").write_text(start.commit + "\n", encoding="utf-8")
    Path(private, "info").mkdir(exist_ok=True)
    Path(private, "info", "exclude").write_text(start.excludes, encoding="utf-8")
    _git(path, "read-tree", start.commit, private=private)
    # Submodules are skipped: git would run inside them, with their config.
    status = _git(path, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames",
                  "--ignore-submodules=all", private=private)
    names = [os.fsdecode(line[3:]) for line in status.split(b"\0") if line]
    # The agency's own notes are merged back separately (harness_sync).
    names = [name for name in names if name.split("/")[0] != ".agency"]
    diffs: dict[str, str] = {}
    for name in [n for n in names if _may_show(path, n)][:MAX_FILES]:
        if time.monotonic() > until:
            break
        if diff := _diff(path, private, start.commit, name):
            diffs[name] = diff
    ignored = [n for n in dict.fromkeys(map(posixpath.normpath, reported)) if n not in names
               and os.path.isfile(os.path.join(path, n)) and not _git(path, "ls-files", "--", f":(top,literal){n}", private=private)]
    chunks, too_many = _pack(diffs)
    return chunks, [n for n in names if n not in diffs] + too_many + ignored


def _diff(path: str, private: str, commit: str, name: str) -> str | None:
    """The masked diff of one file; ``None`` when a comment cannot hold it."""
    try:
        _stage(path, private, name)
        # Without the exclusion, a file that became a folder would show what is in it.
        raw = _git(path, "diff", "--cached", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color",
                   commit, "--", f":(top,literal){name}", f":(top,exclude,literal){name}/", private=private)
        if len(raw) > CHUNK_CHARS or b"\nBinary files " in raw or b"\0" in raw:
            return None
        text = raw.decode("utf-8")
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        log.info("The edit of one file cannot be kept: %s", exc)
        return None
    return None if any(len(line) > MAX_LINE_CHARS for line in text.split("\n")) else _mask(text)


def _stage(path: str, private: str, name: str) -> None:
    """Put exactly the file *name* in the private index, or its absence; never a folder's contents."""
    full = os.path.join(path, name)
    folder = os.path.dirname(full)
    inside = os.path.realpath(folder) == os.path.join(os.path.realpath(path), os.path.dirname(name)).rstrip("/")
    if not inside or not os.path.lexists(full) or (os.path.isdir(full) and not os.path.islink(full)):
        _git(path, "update-index", "--force-remove", "--", name, private=private)
        return
    if os.path.islink(full):
        mode, content, how = "120000", os.fsencode(os.readlink(full)), ["--no-filters"]
    else:
        mode = "100755" if os.access(full, os.X_OK) else "100644"
        content, how = Path(full).read_bytes(), [f"--path={name}"]
    blob = _git(path, "hash-object", "-w", "--stdin", *how, private=private, stdin=content).decode().strip()
    _git(path, "update-index", "--add", "--replace", "--cacheinfo", f"{mode},{blob},{name}", private=private)


def _mask(diff: str) -> str:
    """Hide what looks like a secret. The shared redactor goes first: it knows whole key blocks."""
    text = redact_text(diff)
    for pattern in _SECRETS:
        text = pattern.sub(
            lambda m: m.group(0)[: m.start(1) - m.start()] + "***" + m.group(0)[m.end(1) - m.start():], text)
    return text


def _may_show(root: str, name: str) -> bool:
    """False for a secret or runtime file, a repository of its own, and one too big to read."""
    full = os.path.join(root, name)
    if name.endswith("/") or is_excluded(name) or is_protected(root, full):
        return False
    return not os.path.isfile(full) or os.path.getsize(full) <= MAX_FILE_BYTES


def _pack(diffs: dict[str, str]) -> tuple[list[str], list[str]]:
    """Group whole file diffs into at most MAX_COMMENTS chunks; smallest files first."""
    chunks: list[str] = []
    left_out: list[str] = []
    for name, diff in sorted(diffs.items(), key=lambda item: len(item[1])):
        if chunks and len(chunks[-1]) + len(diff) <= CHUNK_CHARS:
            chunks[-1] += diff
        elif len(chunks) < MAX_COMMENTS and len(diff) <= CHUNK_CHARS:
            chunks.append(diff)
        else:
            left_out.append(name)
    return chunks, left_out


def _listed(names: list[str]) -> str:
    """Names for a comment, shortened so it always fits and valid as text."""
    shown = ", ".join(name[:200].encode("utf-8", "backslashreplace").decode() for name in names[:_NAMES_SHOWN])
    return shown + (f" and {len(names) - _NAMES_SHOWN} more" if len(names) > _NAMES_SHOWN else "")
