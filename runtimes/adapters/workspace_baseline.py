"""A git baseline for a plain copy of the agent workspace.

Production 2026-10-15: Render's /app has no .git, so ``InternalAgentAdapter``
ran every task in a plain copy. The E2B seed failed ("not a git repository")
and the sandbox started empty, and the judge had no baseline to diff the
agent's edits against ("git diff 0 chars" on every brief).
"""

from __future__ import annotations

import fnmatch
import logging
import os
import shutil
import stat
import subprocess  # nosec B404 - fixed git argv, list form, no shell
import tempfile
import time
from pathlib import Path, PurePath

log = logging.getLogger("qwen-proxy")

# Never committed, so never seeded into a sandbox or shown to a model: secrets,
# then the app's own runtime state (local databases, provider records, chat
# history), which is user data and is not part of any task. A sandbox is a
# third-party service, so anything matched here must not reach one.
#
# A denylist cannot be complete. It is the backstop for the fallback paths (a
# plain copy, a directory walk); a real git checkout is protected first by what
# it tracks.
BASELINE_EXCLUDES = (
    ".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", ".ssh/", ".aws/", ".kube/", ".gnupg/",
    ".netrc", ".npmrc", ".pypirc", ".git-credentials", "credentials.json", "token.json", "keys.json",
    "service-account*.json", "secrets.json", "secrets.yaml", "secrets.yml",
    ".data/", "*.db", "*.db3", "*.sqlite", "*.sqlite3", "*-wal", "*-shm", "*-journal",
    ".instance_id", ".activation_audit.jsonl",
    # Altare's own files in the app directory: `env` holds every secret of the deployment.
    ".altare/",
)
# Templates are meant to be read and edited (.env.example is tracked on purpose
# and CLAUDE.md rule 37 requires updating it). Excluding one made an agent's new
# copy overwrite the real file on the way back.
TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")
# The same patterns as bare, lower-case names, matched one path component at a time.
EXCLUDED_NAMES = tuple(pattern.rstrip("/").lower() for pattern in BASELINE_EXCLUDES)
# RepowiseIntelligence writes thousands of generated pages here; git ignores it too.
GENERATED_DIR = ".Codex"
# Folders one run makes under the temporary folder and removes itself when it ends.
# Give any new one the "llm-task-" prefix: these are left out of copies and cleaned up.
TASK_DIRS = ("llm-task-*", "task-resume-*")
# A git worktree: registered with git, and removed through it.
_WORKTREE_DIR = "llm-task-wt-*"
# On Altare the temporary folder is the app folder, so each copy also held every earlier
# task folder, nested ever deeper, until the disk was full and the site went down.
# The longest TASK_EXECUTION_TIMEOUT_SEC allowed is 24 h; a folder's own time does not
# change with edits deeper inside, so a younger one may still be in use by another process.
LEFTOVER_AGE_S = 25 * 3600
# A task copy takes about 90 MB and several run at once; Altare's /tmp cannot hold them.
MIN_TEMP_FREE_BYTES = 1024 ** 3
# Used in the app folder instead. Its name matches TASK_DIRS, so copies leave it out.
ROOMY_TEMP_DIR = "llm-task-tmp"
_replaced_temp_dir: str | None = None
_COPY_SKIP = (".git", "__pycache__", "*.pyc", "node_modules", ".venv", GENERATED_DIR)


def is_special(path: str) -> bool:
    """True for a pipe, socket or device: one of these fails a whole ``copytree``."""
    try:
        mode = os.lstat(path).st_mode
    except OSError:
        return False
    return not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode))


def _name_excluded(name: str) -> bool:
    lowered = name.lower()
    if lowered.endswith(TEMPLATE_SUFFIXES):
        return False
    return any(fnmatch.fnmatchcase(lowered, pattern) for pattern in EXCLUDED_NAMES)


def is_excluded(rel_path: str) -> bool:
    """True when any component of *rel_path* is a secret or runtime-state name."""
    return any(_name_excluded(part) for part in PurePath(rel_path).parts)


def is_protected(root: str, path: str) -> bool:
    """True when an agent may not see or change the file at *path* inside *root*.

    Covers secrets, the host's runtime state, and pipes, which would block a read.
    Both the name used and the file a link leads to count.
    """
    real = os.path.realpath(path)  # also drops a trailing slash, which would hide a pipe
    if is_special(real):
        return True
    root = os.path.realpath(root)
    parent = os.path.realpath(os.path.dirname(path))
    named = os.path.join(parent, os.path.basename(path))
    return any(is_excluded(os.path.relpath(p, root)) for p in (named, real))


def _is_task_dir(path: str) -> bool:
    """True for a task folder; a project's own file may have a name like that."""
    name = os.path.basename(path)
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in TASK_DIRS) and os.path.isdir(path)


def copy_ignore(root: str, directory: str, names: list[str]) -> set[str]:
    """``shutil.copytree`` ignore callback, bound to *root*: bulky dirs, secrets and links to them, pipes."""
    return {
        name for name in names
        if _name_excluded(name) or any(fnmatch.fnmatchcase(name, skip) for skip in _COPY_SKIP)
        or _is_task_dir(os.path.join(directory, name))
        or is_special(os.path.join(directory, name))
        or os.path.islink(os.path.join(directory, name)) and is_protected(root, os.path.join(directory, name))
    }


def _temp_dir() -> str | None:
    """The temporary folder in use; ``None`` when nothing is writable, as on a full disk."""
    try:
        return tempfile.gettempdir()
    except OSError:
        return None


def _is_too_small(current: str | None, app_dir: str) -> bool:
    if current is None or os.path.realpath(current) == os.path.realpath(app_dir):
        return True  # the app folder: Python's last resort when /tmp is full
    free = shutil.disk_usage(current).free
    return free < MIN_TEMP_FREE_BYTES and shutil.disk_usage(app_dir).free > free


def use_roomy_temp_dir(app_dir: str | None = None) -> str | None:
    """Move this process's temporary folder to the app's disk when the current one is too small.

    Production 2026-12-23: tasks failed with "No space left on device" in Altare's small
    /tmp. Once it was full at startup, Python fell back to the app folder itself.
    Returns the temporary folder in use; never raises.
    """
    global _replaced_temp_dir
    current = _temp_dir()
    try:
        app_dir = os.path.abspath(app_dir or os.getcwd())
        if not _is_too_small(current, app_dir):
            return current
        target = os.path.join(app_dir, ROOMY_TEMP_DIR)
        os.makedirs(target, mode=0o700, exist_ok=True)
        # Also proves it can be written to. Without a config here, pytest and git in a task
        # folder would search upwards and use the app's own settings and repository.
        Path(target, "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    except OSError as exc:
        log.warning("Keeping the temporary folder %s: %s", current, exc)
        return current
    os.environ.setdefault("GIT_CEILING_DIRECTORIES", target)
    _replaced_temp_dir = current
    tempfile.tempdir = target
    log.info("Temporary folder is now %s instead of %s", target, current)
    return target


def _places_with_task_dirs(app_dir: str) -> list[str]:
    """Every folder an earlier start may have used: which one is in use can change per start."""
    places = (_temp_dir(), _replaced_temp_dir, app_dir, os.path.join(app_dir, ROOMY_TEMP_DIR))
    return list(dict.fromkeys(os.path.realpath(place) for place in places if place))


def _is_leftover(entry: os.DirEntry[str], max_age_s: float) -> bool:
    if entry.name == ROOMY_TEMP_DIR or fnmatch.fnmatchcase(entry.name, _WORKTREE_DIR):
        return False
    return (any(fnmatch.fnmatchcase(entry.name, pattern) for pattern in TASK_DIRS)
            and entry.is_dir(follow_symlinks=False)
            and time.time() - entry.stat(follow_symlinks=False).st_mtime >= max_age_s)


def remove_leftover_task_dirs(max_age_s: float = LEFTOVER_AGE_S, app_dir: str | None = None) -> int:
    """Delete task folders a killed process left behind; return how many. Never raises."""
    removed = 0
    try:
        places = _places_with_task_dirs(os.path.abspath(app_dir or os.getcwd()))
    except OSError as exc:
        log.warning("Could not look for leftover task folders: %s", exc)
        return 0
    for place in places:
        try:
            entries = list(os.scandir(place))
        except OSError:
            continue  # not every place exists on every machine
        for entry in entries:
            try:
                if _is_leftover(entry, max_age_s):
                    shutil.rmtree(entry.path)
                    removed += 1
            except OSError as exc:
                log.warning("Could not remove leftover task folder %s: %s", entry.name, exc)
    if removed:
        log.info("Removed %d leftover task folder(s)", removed)
    return removed


def only_vanished_files(exc: Exception) -> bool:
    """True when a ``copytree`` only missed files deleted while it ran: the copy is usable."""
    return isinstance(exc, shutil.Error) and all(
        not os.path.lexists(src) for src, _dst, _why in exc.args[0])


def _git_exclude_lines() -> list[str]:
    """Patterns for ``.git/info/exclude``, re-including the template files."""
    return [*BASELINE_EXCLUDES, f"{GENERATED_DIR}/", *(f"!*{suffix}" for suffix in TEMPLATE_SUFFIXES)]

_IDENTITY = ["-c", "user.email=agent@localhost", "-c", "user.name=Agent", "-c", "core.hooksPath=/dev/null",
             "-c", "commit.gpgsign=false"]


def git_baseline(path: str) -> bool:
    """Make *path* a git repo with one commit of its files; False on failure (best-effort)."""
    try:
        _git(path, "init", "-q")
        exclude = Path(path, ".git", "info", "exclude")
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("\n".join(_git_exclude_lines()) + "\n", encoding="utf-8")
        _git(path, "add", "-A")
        _add_ignored_templates(path)
        _git(path, *_IDENTITY, "commit", "-q", "--allow-empty", "-m", "task baseline")
        return True
    except (subprocess.SubprocessError, OSError) as exc:
        log.warning("Could not give the task copy a git baseline: %s", exc)
        return False


def _add_ignored_templates(path: str) -> None:
    """Track template files a workspace ``.gitignore`` hides (e.g. ``.env*``).

    ``.gitignore`` outranks ``.git/info/exclude``, so the ``!*.example`` lines
    there cannot restore them; without this the tracked-file seed omits them.
    """
    listed = subprocess.run(  # nosec B603, B607 - fixed git argv, list form, no shell
        ["git", "ls-files", "--others", "--ignored", "--exclude-standard", "-z"],
        cwd=path, check=True, capture_output=True, text=True, timeout=120,
    ).stdout
    templates = [
        f for f in listed.split("\0")
        if f and f.lower().endswith(TEMPLATE_SUFFIXES) and not is_excluded(f)
    ]
    for start in range(0, len(templates), 200):
        _git(path, "add", "-f", "--", *templates[start:start + 200])


def _git(cwd: str, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, timeout=120)  # nosec - fixed git argv, list form
