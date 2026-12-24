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

from packages.task_dirs import is_abandoned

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
# A git worktree: also registered with git, which has to forget it.
_WORKTREE_DIR = "llm-task-wt-*"
# On Altare the temporary folder is the app folder, so each copy also held every earlier
# task folder, nested ever deeper, until the disk was full and the site went down.
# The longest TASK_EXECUTION_TIMEOUT_SEC allowed is 24 h; a folder's own time does not
# change with edits deeper inside, so a younger one may still be in use by another process.
LEFTOVER_AGE_S = 25 * 3600
# A folder no live process holds is a leftover much sooner. Not at once: its maker marks
# it just after making it, and a program an agent started may not mark its own.
ABANDONED_AGE_S = 600
# Altare's /tmp is small: one task copy filled it, and every later task failed with "No
# space left on device". Once it is full, Python falls back to the app folder by itself.
ROOMY_TEMP_BYTES = 2 * 1024 ** 3
APP_TEMP_DIR = "llm-task-tmp"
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
    if os.path.commonpath((root, real)) != root and is_excluded(real):
        return True  # outside the workspace every folder on the way counts, not only those below root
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


_replaced_temp_dirs: list[str] = []  # still searched for leftovers


def use_roomy_temp_dir(app_root: str | os.PathLike[str]) -> str | None:
    """Move the temporary folder onto the app's disk when the usual one is too small.

    Returns the folder in use. Never raises: tasks can still run in the usual one.
    """
    current = _temp_dir()
    target = os.path.join(os.path.abspath(app_root), APP_TEMP_DIR)
    try:
        free, app_free = shutil.disk_usage(current or app_root).free, shutil.disk_usage(app_root).free
        fell_back = current is None or os.path.samefile(current, app_root)
        if not fell_back and (free >= ROOMY_TEMP_BYTES or app_free <= free):
            return current
        os.makedirs(target, mode=0o700, exist_ok=True)
        with tempfile.TemporaryFile(dir=target) as probe:
            probe.write(b"x")
        # Without its own config here, pytest in a task folder searches upwards and uses the app's.
        Path(target, "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    except OSError as exc:
        log.warning("Temporary folder stays %s: %s", current, exc)
        return current
    _keep_git_below(target)
    _replaced_temp_dirs.extend(d for d in (os.environ.get("TMPDIR"),) if d and d != target)
    os.environ["TMPDIR"] = target  # child processes (git, tests, checks) pick their own folder
    tempfile.tempdir = target
    log.info("Temporary folder is now %s: %s has %d MB free, the app's disk %d MB",
             target, current, free // 2**20, app_free // 2**20)
    return target


def _keep_git_below(folder: str) -> None:
    """Stop git in a task folder that is not a repository from finding the app's own."""
    ceilings = [c for c in os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep) if c]
    if folder not in ceilings:
        os.environ["GIT_CEILING_DIRECTORIES"] = os.pathsep.join([folder, *ceilings])


def _usual_temp_dirs() -> list[str]:
    """Where Python looks for a temporary folder; it skips a full one, which needs cleaning most."""
    candidates = getattr(tempfile, "_candidate_tempdir_list", None)
    return [*(candidates() if candidates else []), *_replaced_temp_dirs]


def _places_with_task_dirs(app_dir: str) -> list[str]:
    """Every folder an earlier start may have used: which one is in use can change per start."""
    places = (_temp_dir(), *_usual_temp_dirs(), app_dir, os.path.join(app_dir, APP_TEMP_DIR))
    return list(dict.fromkeys(os.path.realpath(place) for place in places if place))


def _task_dirs_in(place: str) -> list[os.DirEntry[str]]:
    """The task folders directly in *place*; links are left out."""
    try:
        with os.scandir(place) as entries:
            return [entry for entry in entries
                    if entry.name != APP_TEMP_DIR and entry.is_dir(follow_symlinks=False)
                    and any(fnmatch.fnmatchcase(entry.name, pattern) for pattern in TASK_DIRS)]
    except OSError:
        return []  # not every place exists on every machine


def task_dir_paths(app_dir: str) -> list[str]:
    """Every task folder on this machine, in use or not."""
    return [entry.path for place in _places_with_task_dirs(os.path.abspath(app_dir))
            for entry in _task_dirs_in(place)]


def _is_leftover(entry: os.DirEntry[str], max_age_s: float) -> bool:
    age = time.time() - entry.stat(follow_symlinks=False).st_mtime
    return age >= max_age_s or age >= ABANDONED_AGE_S and is_abandoned(entry.path)


def remove_tree(path: str) -> None:
    """``shutil.rmtree`` that also gets rid of read-only folders, which a copy keeps."""
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return
    except PermissionError:
        os.chmod(path, 0o700)
        for dirpath, dirnames, _files in os.walk(path):
            for name in dirnames:
                full = os.path.join(dirpath, name)
                if not os.path.islink(full):
                    os.chmod(full, 0o700)
        shutil.rmtree(path)


def _forget_worktrees(app_dir: str) -> None:
    """Let git drop its record of worktrees whose folder is gone."""
    try:
        _git(app_dir, "worktree", "prune")
    except (subprocess.SubprocessError, OSError) as exc:
        log.debug("git worktree prune: %s", exc)


def remove_leftover_task_dirs(max_age_s: float = LEFTOVER_AGE_S, app_dir: str | None = None) -> int:
    """Delete task folders that nothing uses any more; return how many. Never raises."""
    removed = 0
    worktree = False
    try:
        app_dir = os.path.abspath(app_dir or os.getcwd())
        places = _places_with_task_dirs(app_dir)
    except OSError as exc:
        log.warning("Could not look for leftover task folders: %s", exc)
        return 0
    for place in places:
        for entry in _task_dirs_in(place):
            try:
                if _is_leftover(entry, max_age_s):
                    remove_tree(entry.path)
                    removed += 1
                    worktree = worktree or fnmatch.fnmatchcase(entry.name, _WORKTREE_DIR)
            except OSError as exc:
                log.warning("Could not remove leftover task folder %s: %s", entry.name, exc)
    if worktree:
        _forget_worktrees(app_dir)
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
