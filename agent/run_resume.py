"""agent/run_resume.py — let a re-queued task continue from its last finished step.

A task run plans, then works through its steps in a throwaway workspace. When the
brain went away, the time ran out or the process died, that workspace was deleted
and the next attempt planned and redid everything. ``RunResume`` saves the plan and
every applied step (with the exact file contents it produced) in the shared run
checkpoint store (``packages/runs/checkpoints.py``), and puts them back before the
next attempt's first step.

Saved work is only reused when it is still true:

* same task text and discussion (``fingerprint``), so a follow-up or a failed
  verification always gets a fresh plan;
* each file is still what it was when the run started, so another change to it is
  never reverted;
* on a different revision of the repository the step's checks are run again, and a
  step that no longer passes is redone along with everything after it.

Contents that look like they hold a credential are never saved: that step and the
ones after it are simply redone. Nothing here raises into the agent loop.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import posixpath
import re
import shlex
import subprocess  # nosec B404 - constant git argv, list form
import time
import uuid
import weakref
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from agent import judge_brief, step_effects
from agent.models import AgentPlan
from packages.security.git_dirs import is_gits_own
from packages.task_dirs import TaskDir
from runtimes.adapters.workspace_baseline import is_protected

log = logging.getLogger("qwen-proxy")

SCHEMA = 1
MAX_STATE_BYTES = 2_000_000
MAX_OBSERVATION_CHARS = 4_000
MAX_ANSWER_CHARS = 20_000  # a finish answer is the result of an analysis: more than is ever shown of one
# Attempts that ended without finishing one more step, and not because of an outage.
MAX_STALLS = 3
# Leftovers of running tools, for a repository that does not ignore them.
_CACHES = step_effects.CACHES
OUTAGE = "outage"
TIME_BUDGET = "time_budget"

# Phrases the brain failover raises (packages/ai/failover_client.py), never loose
# words a model could have written.
OUTAGE_MARKERS = (
    "all brain providers exhausted",
    "brain provider attempt(s) failed",
    "all configured llm providers failed",
)


def is_outage_text(text: Any) -> bool:
    """True when *text* carries the failover chain's own "no provider answered" error."""
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in OUTAGE_MARKERS)


def is_outage_error(exc: BaseException) -> bool:
    """True when *exc* is the failover chain giving up. A ``ValueError`` (invalid JSON or
    fields) quotes what a model wrote, so its text proves nothing."""
    return not isinstance(exc, ValueError) and is_outage_text(exc)


def is_outage_step(result: dict[str, Any]) -> bool:
    """True when a step failed because no brain answered, not because of the work.

    The loop marks it where the call failed: ``issues`` also holds test output and model
    text, which can quote the same words (this repository tests its own failover).
    """
    return result.get("status") == "failed" and result.get("outage") is True


def outage_step(step: dict[str, Any], exc: BaseException) -> dict[str, Any]:
    """The result of a step whose model call found no provider."""
    return {"step_id": step["id"], "description": step["description"], "status": "failed",
            "issues": [str(exc)], "changed_files": [], "observations": [], "outage": True}


def task_fingerprint(*parts: Any) -> str:
    """Digest of what the task asks for; a change means the old plan is out of date."""
    return hashlib.sha256(json.dumps(parts, default=str).encode("utf-8")).hexdigest()


def _digest(content: str | None) -> str | None:
    return None if content is None else hashlib.sha256(content.encode("utf-8")).hexdigest()


def _git(root: Path, *args: str, index: str | None = None) -> str | None:
    env = {**os.environ, "GIT_INDEX_FILE": index} if index else None
    try:
        proc = subprocess.run(  # nosec B603 B607 - constant git argv, list form (no shell)
            ["git", *args], cwd=root, capture_output=True, timeout=60, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.decode("utf-8", errors="replace") if proc.returncode == 0 else None


def _slim(result: dict[str, Any]) -> dict[str, Any]:
    """The step result without bulky tool output (the judge reads the findings)."""
    observations = []
    for obs in result.get("observations") or []:
        if isinstance(obs, dict):
            limit = MAX_ANSWER_CHARS if obs.get("tool") == "finish" else MAX_OBSERVATION_CHARS
            observations.append({**obs, "result": judge_brief.clip(str(obs.get("result", "")), limit)})
    return {**result, "observations": observations}


def _keep_fingerprints(result: dict[str, Any], saved: dict[str, Any]) -> dict[str, Any]:
    """Undo redaction of content digests: a path such as ``token.py`` blanked its digest."""
    if "file_fingerprints" in result:
        saved["file_fingerprints"] = result["file_fingerprints"]
    for raw, kept in zip(result.get("check_results") or [], saved.get("check_results") or []):
        if isinstance(raw, dict) and "fingerprints" in raw:
            kept["fingerprints"] = raw["fingerprints"]
    return saved


class RunResume:
    """Saved progress of one task, bound to the workspace of the current attempt."""

    def __init__(self, key: str, fingerprint: str, root: str | Path) -> None:
        self.key = f"task-resume-{key}"
        self.fingerprint = fingerprint
        self.root = Path(root)
        self.revision: str | None = None
        self.plan: AgentPlan | None = None
        self.steps: list[dict[str, Any]] = []
        self.done: set[int] = set()
        self.restored = 0
        self.stalls = 0
        self._contiguous = True
        self._loaded: dict[str, Any] | None = None  # the stored progress, while it is being put back
        self._bound = False  # the run edits the checkout that the fingerprint names
        self._before: dict[str, str | None] = {}  # files a restore wrote, as they were
        self._tree: str | None = None  # git tree of the working files after the last step
        self._indexed = False
        self._base_paths: frozenset[str] | None = None
        self._index = f"task-resume-{uuid.uuid4().hex}.index"
        scratch = TaskDir("task-resume-")
        self._scratch = scratch.name
        weakref.finalize(self, scratch.cleanup)

    @classmethod
    def from_context(cls, context: dict[str, Any], root: str | Path) -> "RunResume | None":
        """The resume handle the task coordinator asked for, or ``None``."""
        info = context.get("resume")
        if not isinstance(info, dict) or not info.get("key"):
            return None
        # Edits belong to the repository and branch they were made for.
        target = task_fingerprint(info.get("fingerprint"), context.get("repo_url"), context.get("base_branch"))
        return cls(str(info["key"]), target, root)

    # ── restore ──────────────────────────────────────────────────────────────

    async def restore(self, runner: Any, max_steps: int) -> list[dict[str, Any]]:
        """Put finished steps back and return their results; sets ``plan`` when one is reused."""
        from packages.runs import checkpoints

        try:
            self.revision = ((await asyncio.to_thread(_git, self.root, "rev-parse", "HEAD")) or "").strip() or None
            # The clone can fail and leave another checkout here: bind to what it really is.
            origin = (await asyncio.to_thread(_git, self.root, "remote", "get-url", "origin") or "").strip()
            self.fingerprint = task_fingerprint(self.fingerprint, re.sub(r"//[^/@]*@", "//", origin))
            self._bound = not await self._sandbox_differs(runner)
            state = await self._load() if self._bound else None
            if state is None:
                return []
            self._loaded = state
            # Counted before anything is written, so progress that cannot be restored is
            # dropped after MAX_STALLS attempts even when each of them ends right here.
            if not await checkpoints.save({**state, "stalls": int(state.get("stalls") or 0) + 1}):
                return []  # an attempt that cannot be counted could repeat for ever
            self.plan = AgentPlan(**state["plan"])
            self.stalls = int(state.get("stalls") or 0) + 1
            same_revision = bool(self.revision) and state.get("revision") == self.revision
            for saved in state.get("steps") or []:
                if len(self.steps) >= max_steps or not await self._restore_step(runner, saved, same_revision):
                    break
            self.restored = len(self.steps)
            await self._save()
            self._tree = await self._working_tree(runner)
            self._loaded = None
            log.info("Resuming %s: %d of %d step(s) already done", self.key, self.restored,
                     len(self.plan.steps))
            return [saved["result"] for saved in self.steps]
        except Exception:
            log.warning("Resume of %s failed; starting over", self.key, exc_info=True)
            await self._undo(runner)
            self._forget()
            return []

    async def _load(self) -> dict[str, Any] | None:
        from packages.runs import checkpoints

        for state in await checkpoints.load_latest(self.key):
            if state.get("schema") != SCHEMA or state.get("fingerprint") != self.fingerprint:
                return None  # another version of the task: its older copies are stale too
            if int(state.get("stalls") or 0) >= MAX_STALLS:
                log.info("Resume of %s dropped: %d attempts without progress", self.key, MAX_STALLS)
                return None
            return state
        return None

    async def _sandbox_differs(self, runner: Any) -> bool:
        """True unless an attached sandbox is known to hold the workspace checked here.

        The host clone can fail while the sandbox's succeeds. Its edits then belong to another
        repository than the fingerprint says, so they are neither restored nor saved.
        """
        if getattr(runner, "_mcp", None) is None:
            return False
        raw = json.loads(await runner._mcp.call_tool(
            "run_command", {"cmd": "git log -1 --format='%H|%P|%s'", "timeout": 30}))
        head, _, rest = str(raw.get("stdout") or "").strip().partition("|")
        # A sandbox filled from this workspace starts at its own parentless "seed" commit
        # (services/e2b_sandbox.py::seed_from_worktree): same files, another id.
        return raw.get("exit_code") != 0 or not head or (rest != "|seed" and head != self.revision)

    async def _git_in(self, runner: Any, *args: str) -> str | None:
        """git on the files the run edits (sandbox or workspace), through a private index."""
        if getattr(runner, "_mcp", None) is None:
            index = str(Path(self._scratch) / self._index)
            return await asyncio.to_thread(_git, self.root, *args, index=index)
        cmd = f"GIT_INDEX_FILE=/tmp/{self._index} git {shlex.join(args)}"  # nosec B108 - inside the sandbox
        raw = json.loads(await runner._mcp.call_tool("run_command", {"cmd": cmd, "timeout": 60}))
        return str(raw.get("stdout") or "") if raw.get("exit_code") == 0 else None

    async def _working_tree(self, runner: Any) -> str | None:
        """Tree id of every file that is not ignored, or ``None`` when git cannot tell."""
        if not self._indexed:
            # From an empty index, ``add`` would skip a tracked file that .gitignore also names.
            self._indexed = await self._git_in(runner, "read-tree", "HEAD") is not None
        if not self._indexed or await self._git_in(runner, "add", "-A") is None:
            return None
        return (await self._git_in(runner, "write-tree") or "").strip() or None

    async def _changes(self, runner: Any) -> dict[str, str] | None:
        """``{path: status}`` of what really changed since the last step, by whatever means:
        a shell command or a sub-agent does not report the files it edits."""
        last, self._tree = self._tree, await self._working_tree(runner)
        if last is None or self._tree is None:
            return None
        out = await self._git_in(runner, "-c", "core.quotePath=false", "diff", "--no-renames",
                                 "--raw", last, self._tree)
        if out is None:
            return None
        changes: dict[str, str] = {}
        for line in out.splitlines():
            meta, _, path = line.partition("\t")
            leftover = any(p in _CACHES or p.startswith(".coverage.") for p in path.split("/"))
            if leftover and (tracked := await self._tracked()) is None:
                return None
            if not path or (leftover and path not in tracked):
                continue
            old_mode, new_mode, _, _, status = meta.lstrip(":").split()
            # Only text can be put back: no link (writing or deleting it would hit its target),
            # submodule, executable created, deleted or changed in mode (its mode would be
            # lost), or name that git has to quote.
            plain = {old_mode, new_mode} <= {"000000", "100644"} or old_mode == new_mode == "100755"
            if not plain or path.startswith('"'):
                log.info("%s cannot be saved: %s is not a plain file", self.key, path)
                return None
            changes[path] = status
        return changes

    async def _tracked(self) -> frozenset[str] | None:
        """Paths in the base revision, or ``None`` when git cannot tell."""
        if self._base_paths is None:
            names = await asyncio.to_thread(_git, self.root, "-c", "core.quotePath=false", "ls-tree",
                                            "-r", "--name-only", str(self.revision))
            if names is None:
                return None
            self._base_paths = frozenset(names.splitlines())
        return self._base_paths

    async def _restore_step(self, runner: Any, saved: dict[str, Any], same_revision: bool) -> bool:
        files: dict[str, dict[str, Any]] = saved.get("files") or {}
        # A step may report "./a.md" where git says "a.md".
        written = {posixpath.normpath(path) for step in self.steps for path in step["files"]}
        known = {path for path in files if posixpath.normpath(path) in written}
        folders = {str(parent) for path in written for parent in PurePosixPath(path).parents}
        for path, entry in files.items():
            target = self.root / path
            # The file tools refuse to write an existing one: the resume would fail each time.
            if os.path.lexists(target) and is_protected(str(self.root), str(target)):
                log.info("Resume of %s stops before step %s: %s is a protected file", self.key,
                         saved["result"].get("step_id"), path)
                return False
            above = {str(parent) for parent in PurePosixPath(posixpath.normpath(path)).parents}
            if (target.is_dir() or any(parent.is_file() for parent in target.parents)
                    or posixpath.normpath(path) in folders or above & written):
                log.info("Resume of %s stops before step %s: %s swaps a file and a folder", self.key,
                         saved["result"].get("step_id"), path)
                return False  # redone instead; the steps before it are kept
            if path not in known and await self._original(path) != entry.get("base"):
                log.info("Resume of %s stops before step %s: %s changed since", self.key,
                         saved["result"].get("step_id"), path)
                return False
        # A rollback must restore the file byte for byte, so it reads the whole
        # file: runner._safe_read() stops at 200 000 characters, and writing that
        # prefix back left a truncated file for the next step.
        before = {path: self._snapshot(path) for path in files}
        if getattr(runner, "_mcp", None) is not None and any(
                before[path] is not None and entry.get("base") is None and path not in known
                for path, entry in files.items()):
            log.info("Resume of %s stops: the workspace has a file the sandbox was not given", self.key)
            return False  # a rollback would send its contents to the sandbox
        for path, entry in files.items():
            self._before.setdefault(path, before[path])
            await self._write(runner, path, entry["content"])
        result = dict(saved["result"])
        reported = [path for path in files if path in (result.get("changed_files") or [])]
        if files and not same_revision:
            issues = await runner._empirical_verify_async([p for p, e in files.items() if e["content"] is not None])
            if issues:
                log.info("Resume of %s redoes step %s: its checks no longer pass", self.key, result.get("step_id"))
                await self._put_back(runner, before)
                return False
            result["executed_checks"] = list(getattr(runner, "_last_executed_checks", []))
        runner._applied_content = {**(getattr(runner, "_applied_content", {}) or {}),
                                   **{path: files[path]["content"] or "" for path in reported}}
        if reported and not same_revision:
            result.update(runner._step_evidence(reported))
        self.steps.append({"result": result, "files": files})
        self.done.add(int(result["step_id"]))
        return True

    def _snapshot(self, path: str) -> str | None:
        """The file exactly as it is now, for a rollback that restores it verbatim.

        ``None`` means it does not exist, and a rollback deletes it. A file that cannot be
        read therefore raises: the restore stops before it has written anything there.
        """
        if not (self.root / path).resolve().is_relative_to(self.root.resolve()):
            raise ValueError("path leaves the workspace")
        try:
            return (self.root / path).read_bytes().decode("utf-8")
        except FileNotFoundError:
            return None

    async def _original(self, path: str) -> str | None:
        """Digest of *path* as it was when this attempt started (``None``: it did not exist)."""
        if not self.revision:
            raise ValueError("workspace has no git revision to compare against")
        return _digest(await asyncio.to_thread(_git, self.root, "show", f"{self.revision}:{path}"))

    async def _put_back(self, runner: Any, contents: dict[str, str | None]) -> None:
        for path, content in contents.items():
            await self._write(runner, path, content)

    async def _write(self, runner: Any, path: str, content: str | None) -> None:
        """Make *path* hold exactly *content* everywhere; ``None`` means it does not exist."""
        target = (self.root / path).resolve()
        if not target.is_relative_to(self.root.resolve()):
            raise ValueError("saved path leaves the workspace")
        if is_gits_own(str(self.root), path):
            raise ValueError("saved path is one of git's own files")
        if content is None:
            await _remove(runner, path)
            self._delete(path)
            return
        await _apply(runner, path, content)
        if target.exists():
            target.write_bytes(content.encode("utf-8"))  # the write above translates line endings

    def _delete(self, path: str) -> None:
        """Delete *path* and the folders that leaves empty, which git does not know."""
        target = self.root / path
        target.unlink(missing_ok=True)
        for parent in target.parents:
            if parent == self.root or not parent.is_dir() or any(parent.iterdir()):
                return
            parent.rmdir()

    async def _undo(self, runner: Any) -> None:
        """Take back only the files this restore wrote; the workspace may hold other work."""
        runner._applied_content = {}
        try:
            await self._put_back(runner, self._before)
        except Exception as exc:
            # Going on would mix half-restored files into new work, so the run ends here.
            # The saved progress stays: the next attempt has a clean workspace, and a
            # replacement attempt may already own it.
            raise RuntimeError(f"could not undo a partial resume of {self.key}") from exc

    def _forget(self) -> None:
        self._loaded = None
        self.plan, self.steps, self.done, self.restored, self.stalls = None, [], set(), 0, 0

    # ── save ─────────────────────────────────────────────────────────────────

    async def planned(self, plan: AgentPlan, runner: Any) -> None:
        """Save a fresh plan: planning alone takes minutes on a slow model."""
        from packages.runs.redaction import redact_value

        self._forget()
        self.plan = plan
        ids = [step.id for step in plan.steps]
        self._contiguous = self._bound and len(ids) == len(set(ids))  # ids are how progress is matched
        if not self._contiguous or redact_value(plan.model_dump()) != plan.model_dump():
            # Repeated ids would skip a step; a redacted plan would ask for something else;
            # edits of another checkout must not be saved under this one.
            self.plan, self._contiguous = None, False
            log.info("The plan of %s cannot be resumed; an interrupted run starts over", self.key)
            return
        try:
            self._tree = await self._working_tree(runner)
            await self._save()
        except Exception:
            log.warning("Could not save the plan of %s", self.key, exc_info=True)

    async def record(self, runner: Any, result: dict[str, Any]) -> None:
        """Save an applied step. Steps after one that could not be saved are not saved."""
        if not self._contiguous:
            return
        self._contiguous = False
        try:
            entry = await self._entry(runner, result)
            if entry is None:
                return
            self.steps.append(entry)
            self.stalls = 0
            if not await self._save():
                self.steps.pop()
                return
            self.done.add(int(result["step_id"]))
            self._contiguous = True
        except Exception:
            log.warning("Could not save step progress of %s", self.key, exc_info=True)

    async def _entry(self, runner: Any, result: dict[str, Any]) -> dict[str, Any] | None:
        from packages.runs.redaction import redact_text, redact_value

        if result.get("status") != "applied":
            return None
        changes = await self._changes(runner)
        if changes is None:
            log.info("Step %s of %s is not resumable: its changes are unknown", result.get("step_id"), self.key)
            return None
        files: dict[str, dict[str, Any]] = {}
        gone = set(result.get("deleted_files") or [])
        for path in dict.fromkeys([*(result.get("changed_files") or []), *changes]):
            if path not in changes and posixpath.normpath(path) in gone:
                continue  # written and moved away within this step: nothing to put back
            content = None if changes.get(path) == "D" else await self._current(runner, path)
            # Empty and not seen by git: absent, or ignored. The sandbox cannot say which.
            # A sandbox decodes bytes that are not text into U+FFFD: that is not the file.
            unknown = (path not in changes and not content) or (
                content is not None and ("\ufffd" in content or "\0" in content))
            if unknown or (content is not None and redact_text(content) != content):
                log.info("Step %s of %s is not resumable: %s", result.get("step_id"), self.key,
                         "contents unknown" if unknown else "contents look like a credential")
                return None
            base = await self._original(path)
            if changes.get(path) == "A" and base is not None and not any(path in s["files"] for s in self.steps):
                # The seed left this file out (a secret, or too large). A rollback would send it.
                log.info("Step %s of %s is not resumable: %s was withheld from the sandbox",
                         result.get("step_id"), self.key, path)
                return None
            files[path] = {"content": content, "base": base}
        return {"result": _keep_fingerprints(result, _slim(redact_value(result))), "files": files}

    async def _current(self, runner: Any, path: str) -> str | None:
        """What the step really left in *path*: a tool or command may have edited it last."""
        if getattr(runner, "_mcp", None) is None:
            return self._snapshot(path)
        from agent.write_gate import _current_text

        return await _current_text(runner, path)

    async def _save(self) -> bool:
        from packages.runs import checkpoints

        if self.plan is None:
            return False
        state = {"schema": SCHEMA, "session_id": self.key, "fingerprint": self.fingerprint,
                 "revision": self.revision, "plan": self.plan.model_dump(),
                 "steps": self.steps, "stalls": self.stalls, "saved_at": time.time()}
        if len(json.dumps(state, default=str).encode("utf-8")) > MAX_STATE_BYTES:
            log.info("Progress of %s is too large to save", self.key)
            return False
        return await checkpoints.save(state)

    def replay(self, keep_deleted: bool) -> Iterator[tuple[int, list[str]]]:
        """Put the workspace through the restored steps again, one at a time, for committing.

        Yields ``(step id, files it reported)`` while the workspace holds what that step left,
        so a later edit, move or deletion does not change what the step's commit contains.
        *keep_deleted* leaves committed files that a command deleted without the step reporting it.
        """
        base = {path: entry["base"] for saved in self.steps for path, entry in saved["files"].items()}
        tracked = [path for path, digest in base.items() if digest is not None]
        if tracked:  # the restore has already applied deletions that belong to later steps
            _git(self.root, "checkout", "-q", "HEAD", "--", *tracked)
        committed = {posixpath.normpath(path) for path in tracked}
        for saved in self.steps:
            reported = step_effects.all_files(saved["result"])
            named = {posixpath.normpath(path) for path in reported}  # "./a.md" is git's "a.md"
            for path, entry in saved["files"].items():
                target = self.root / path
                if entry["content"] is None:
                    name = posixpath.normpath(path)
                    if name in named or name not in committed or not keep_deleted:
                        self._delete(path)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(entry["content"].encode("utf-8"))
            committed |= named
            yield int(saved["result"]["step_id"]), reported

    async def sandbox_lost(self) -> None:
        """The sandbox went away, which is no stall either.

        Lost while the saved steps were being put back, this object holds only some of them:
        the progress is then stored again as it was loaded.
        """
        from packages.runs import checkpoints

        if self._loaded is not None:
            await checkpoints.save(self._loaded)
        else:
            await self.interrupted(OUTAGE)

    async def interrupted(self, reason: str) -> None:
        """The run stopped early; an outage is not the plan's fault, so it is no stall."""
        if reason == OUTAGE:
            self.stalls = 0
            await self._save()

    async def clear(self) -> None:
        """The run reached a verdict: the next attempt starts from a fresh plan."""
        from packages.runs import checkpoints

        await checkpoints.clear(self.key)


async def _remove(runner: Any, path: str) -> None:
    """Delete *path* from the sandbox, when one is attached.

    An unavailable sandbox raises: the remaining steps run there, so a change that only
    the workspace got must not count as restored.
    """
    if getattr(runner, "_mcp", None) is None:
        return
    cmd = f"rm -f -- {shlex.quote(path)}"
    if folder := posixpath.dirname(posixpath.normpath(path)):  # and the folders it leaves empty
        cmd += f" && {{ rmdir -p -- {shlex.quote(folder)} 2>/dev/null || true; }}"
    raw = await runner._mcp.call_tool("run_command", {"cmd": cmd, "timeout": 30})
    if json.loads(raw).get("exit_code"):  # a failed command is an answer, not an exception
        raise RuntimeError(f"could not remove {path} from the sandbox")


async def _apply(runner: Any, path: str, content: str) -> None:
    """Write *content* to the sandbox, when one is attached (else raises), and the workspace."""
    if getattr(runner, "_mcp", None) is not None:
        await runner._mcp.call_tool("apply_diff", {"path": path, "new_content": content})
    await asyncio.to_thread(runner.tools.apply_diff, path, content)


def interrupted_result(plan: AgentPlan, steps: list[dict[str, Any]], commits: list[str],
                       summary: str, report: str, reason: str) -> dict[str, Any]:
    """An unfinished run: no verdict and no pull request, only what is done so far."""
    return {"goal": plan.goal, "plan": plan.model_dump(), "steps": steps, "commits": commits,
            "summary": summary, "report": report, "judge": {}, "ui_evidence": [], "pr_url": None,
            "pr_blockers": [], "time_budget_exceeded": reason == TIME_BUDGET, "interrupted": reason}
