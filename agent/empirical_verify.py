"""agent/empirical_verify.py — run the checks on the copy of the code that changed.

The step verifier reads a diff; this module executes it: byte-compile the
changed Python files, then run their matching ``tests/test_<module>*.py``.
A passing pytest run is recorded as an executed check, which is what lets a
judge's approval count as an independent PASS (rule 49, tasks/verification.py).

Where the checks run matters. When an E2B sandbox is attached the agent's edits
live in the sandbox, not on the host, so the checks run there through the
session's ``run_command``. Otherwise they run on the host workspace in a worker
thread, so a slow test suite never blocks the event loop.

Gated by the live ``AGENT_EMPIRICAL_VERIFY`` control (default on).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import subprocess  # nosec B404 - list-form argv only, no shell
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("qwen-proxy")

# pytest exit codes: 2 interrupted (usually a collection error), 4 usage error,
# 5 no tests collected. None of these means "the change is broken"; they mean
# the tests could not run here (often a missing dependency in the sandbox).
_NOT_RUN_CODES = frozenset({2, 4, 5})
_IMPORT_ERRORS = ("ModuleNotFoundError", "ImportError while importing")
_COLLECTION_ERRORS = ("ERROR collecting", "ERROR tests/", "ImportError while loading conftest", *_IMPORT_ERRORS)
_MISSING_MODULE = re.compile(r"No module named '(\w+)(?:\.\w+)*'")  # closing quote: pytest's summary cuts names short
# One-time requirements install per sandbox; large projects take minutes.
_INSTALL_TIMEOUT_S = 300


@dataclass
class CheckOutcome:
    """Issues block the step; checks are the passing runs; notes explain gaps."""

    issues: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # One structured record per check (agent/verification_evidence.CheckResult):
    # passed, failed, not_run, unavailable, timed_out or untrusted — never collapsed.
    results: list[dict[str, Any]] = field(default_factory=list)

    def record(self, check_id: str, strategy: str, status: str, *, files: list[str],
               command: str = "", exit_code: int | None = None, output: str = "",
               reason: str = "", started: float | None = None, attempts: int = 1) -> None:
        """Append a structured check result (redacted on construction)."""
        from agent.verification_evidence import CheckResult

        began = started if started is not None else time.time()
        self.results.append(CheckResult(
            check_id=check_id, strategy=strategy, status=status, command=command,
            exit_code=exit_code, files=list(files), output_tail=output, reason=reason,
            started_at=began, duration_s=round(max(0.0, time.time() - began), 3), attempts=attempts,
        ).model_dump())


def enabled() -> bool:
    """Read the live ``AGENT_EMPIRICAL_VERIFY`` control."""
    from packages.config import settings

    return bool(getattr(settings, "agent_empirical_verify", True))


def timeout_s() -> int:
    """Read the live ``AGENT_EMPIRICAL_VERIFY_TIMEOUT`` control."""
    from packages.config import settings

    return max(10, int(getattr(settings, "agent_empirical_verify_timeout", 120) or 120))


def tests_not_runnable(code: int, output: str) -> bool:
    """True when pytest could not run the tests, as opposed to tests failing."""
    if code in _NOT_RUN_CODES:
        return True
    return code != 0 and any(marker in output for marker in _IMPORT_ERRORS) and " passed" not in output


def is_sandbox(session: Any) -> bool:
    """True when *session* is an attached E2B sandbox."""
    return session is not None and type(session).__name__ == "E2BSandboxSession"


async def _sh(session: Any, cmd: str, timeout: int) -> tuple[int, str]:
    raw = await session.call_tool("run_command", {"cmd": cmd, "timeout": timeout})
    data = json.loads(raw)
    out = (data.get("stdout") or "") + (data.get("stderr") or "")
    return int(data.get("exit_code") or 0), out[-4000:]


async def _cannot_start(session: Any, code: int, output: str) -> bool:
    """True when the tests stop at import because of the project's own code.

    A test that imports a module nobody wrote, or that raises while it loads, is a
    mistake in the change. Only a missing third-party package is the sandbox's fault.
    """
    if not tests_not_runnable(code, output) or not any(m in output for m in _COLLECTION_ERRORS):
        return False
    for name in sorted(set(_MISSING_MODULE.findall(output))):
        _, found = await _sh(session, f"ls -d {name} {name}.py 2>/dev/null; true", 30)
        if not found.strip():
            return False
    return True


async def _sandbox_targets(session: Any, py_files: list[str]) -> list[str]:
    targets = [f for f in py_files if f.rsplit("/", 1)[-1].startswith("test_")]
    stems = [f.rsplit("/", 1)[-1][:-3] for f in py_files if f not in targets]
    if stems:
        globs = " ".join(f"tests/test_{shlex.quote(s)}*.py" for s in stems)
        _, out = await _sh(session, f"ls -1 {globs} 2>/dev/null; true", 30)
        targets += [line.strip() for line in out.splitlines() if line.strip().endswith(".py")]
    return list(dict.fromkeys(targets))


def install_deps_enabled() -> bool:
    """Read the live ``AGENT_SANDBOX_INSTALL_DEPS`` control."""
    from packages.config import settings

    return bool(getattr(settings, "agent_sandbox_install_deps", True))


_NEW_FILES = "git -c core.quotepath=off ls-files --others --exclude-standard"
# "-e ." and build steps write files into the project. Those that are new after the install are not the
# agent's work: git ignores them, so the judge does not see them and no pull request gets them.
_INSTALL = (
    "b=$(mktemp); " + _NEW_FILES + " > $b 2>/dev/null; listed=$?; "
    "python3 -m pip install -q --disable-pip-version-check --prefer-binary -r $f; code=$?; "
    'if [ $listed = 0 ]; then x=$(git rev-parse --git-path info/exclude); mkdir -p "$(dirname "$x")"; '
    + _NEW_FILES + """ | grep -vxF -f $b | sed 's/[][*?\\\\!# ]/\\\\&/g; s|^|/|' >> "$x"; fi; """
    "rm -f $b; exit $code"
)


async def ensure_dependencies(session: Any) -> str | None:
    """Install the project's Python requirements in the sandbox, once per session.

    The base E2B image has no project packages, so every scoped test run failed
    at import ("tests not runnable") and no change could be verified. Installs
    ``requirements.txt`` (falling back to ``backend/requirements.txt``) on the
    first test run of a sandbox and remembers the outcome on the session, so
    later steps pay nothing. Returns a note when the install failed.
    """
    if not install_deps_enabled():
        return None
    done = getattr(session, "_deps_install_result", None)
    if done is not None:
        return done or None
    pick = "f=requirements.txt; [ -f $f ] || f=backend/requirements.txt; [ -f $f ] || exit 3; "
    cmd = pick + _INSTALL
    try:
        code, out = await _sh(session, cmd, _INSTALL_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - timeout or dead sandbox: note it, never retry
        code, out = -1, str(exc)
    if code in (0, 3):
        note = ""
    else:
        note = f"Installing the project's requirements in the sandbox failed (exit {code}): {out[-600:]}"
        log.info("empirical verify: sandbox dependency install failed (exit %s)", code)
    try:
        session._deps_install_result = note
    except AttributeError:  # pragma: no cover - slotted session objects
        pass
    return note or None


# A test runner where a command starts, so "cat pytest.ini" or "pip install pytest" installs nothing.
_RUNS_TESTS = re.compile(
    r"""(?:^|[;&|(`\n]|-l?c\s+['"])\s*(?:\w+=\S*\s+)*(?:timeout\s+\S+\s+)?(?:(?:poetry|uv|pipenv)\s+run\s+)?"""
    r"""(?:(?:\S*/)?python[\d.]*(?:\s+-[a-zA-Z]+)*\s+-m\s+)?(?:make\s+test|(?:\S*/)?(?:pytest|py\.test|unittest|tox))\b(?!\.\w)""")

_QUOTED = re.compile(r"""(-\w*c\s+)?('[^']*'|"[^"]*")""")


def _without_quoted_text(cmd: str) -> str:
    """*cmd* without text that is only printed or passed on. What bash -c or "$(...)" runs stays."""
    def keep(found: re.Match[str]) -> str:
        quoted = found.group(2)
        runs = found.group(1) or (quoted[0] == '"' and ("$(" in quoted or "`" in quoted))
        return found.group(0) if runs else "''"
    return _QUOTED.sub(keep, cmd)


async def _ensure_pytest(session: Any) -> None:
    await _sh(session, "python3 -m pytest --version >/dev/null 2>&1 || python3 -m pip install -q pytest", 180)


async def prepare_test_command(session: Any, cmd: str) -> None:
    """Install what the project needs before the agent's own first test command in a sandbox.

    Only the check after a change installed anything, so a task like "verify that all tests
    pass" found no pytest and no project package and could never succeed (2026-12-31).
    """
    if not is_sandbox(session) or not _RUNS_TESTS.search(_without_quoted_text(cmd)) or not install_deps_enabled():
        return
    if getattr(session, "_test_tools_ready", False):
        return
    session._test_tools_ready = True  # once per sandbox, also when it fails: the agent sees the error
    await ensure_dependencies(session)
    try:
        await _ensure_pytest(session)
    except Exception as exc:  # noqa: BLE001 - the command itself then says what is missing
        log.info("empirical verify: could not install pytest in the sandbox: %s", exc)


# Everything changed since the sandbox was seeded, including commits made
# inside the sandbox and new files the agent created. The base is the commit
# recorded at seed time; never the root commit, which on a shallow clone is an
# arbitrary old commit and showed the judge weeks of unrelated history.
_UNTRACKED_DIFF = (
    "{ git ls-files -z --others --exclude-standard || echo 'fatal: new files not listed' >&2; } | "
    "xargs -0 -r -n 1 git diff --no-index -- /dev/null; true"
)


INCOMPLETE_DIFF = "(INCOMPLETE: some changes could not be read, so files not shown here may have changed too)"


def _sandbox_diff_cmd(session: Any) -> str:
    base = getattr(session, "_base_sha", None)
    base = base if isinstance(base, str) and re.fullmatch(r"[0-9a-f]{40}", base) else "HEAD"
    # The last command always succeeds, so each part says on stderr that it failed.
    return f"git diff --ignore-cr-at-eol --stat --patch {base} || echo 'fatal: no diff' >&2; {_UNTRACKED_DIFF}"


async def sandbox_diff(session: Any, max_chars: int = 12000, unread: str | None = "") -> str | None:
    """The diff of the agent's edits inside the E2B sandbox, for the judge.

    The edits live in the sandbox, not on the host, so a host ``git diff``
    sees nothing; without this the judge saw "Diff: (unavailable)" and
    rejected every sandbox run. Returns *unread* when the diff cannot be read;
    a diff that was read only in part starts with ``INCOMPLETE_DIFF``.
    """
    try:
        raw = await session.call_tool("run_command", {"cmd": _sandbox_diff_cmd(session), "timeout": 60})
        data = json.loads(raw)
        out = data.get("stdout") or ""
        failed = bool(data.get("exit_code")) or bool(
            re.search(r"^(fatal|error):", data.get("stderr") or "", re.MULTILINE))
        if failed and not out.strip():
            return unread
    except Exception as exc:  # noqa: BLE001 - no diff is a gap, not a crash
        log.warning("empirical verify: could not read the sandbox diff: %s", exc)
        return unread
    shown = out if len(out) <= max_chars else out[:max_chars] + f"\n… diff truncated ({len(out)} chars total)"
    return f"{INCOMPLETE_DIFF}\n{shown}" if failed else shown


async def verify_in_sandbox(session: Any, py_files: list[str]) -> CheckOutcome:
    """Byte-compile and run the scoped tests inside the E2B sandbox."""
    result = CheckOutcome()
    limit = timeout_s()
    quoted = " ".join(shlex.quote(f) for f in py_files)
    began = time.time()
    code, out = await _sh(session, f"python3 -m py_compile {quoted}", limit)
    if code != 0:
        result.issues.append(f"Changed files fail to byte-compile (in the sandbox):\n{out}")
        result.record("static:py_compile", "static", "failed", files=py_files, command="py_compile (E2B)",
                      exit_code=code, output=out, started=began)
        return result
    result.record("static:py_compile", "static", "passed", files=py_files, command="py_compile (E2B)",
                  exit_code=0, started=began)
    targets = await _sandbox_targets(session, py_files)
    if not targets:
        result.record("unit:pytest", "unit", "not_run", files=py_files,
                      reason="no tests/test_<module>*.py matches the changed files")
        return result
    note = await ensure_dependencies(session)
    if note:
        result.notes.append(note)
    await _ensure_pytest(session)
    joined = " ".join(shlex.quote(t) for t in targets)
    cmd = f"TESTING=true python3 -m pytest -x -q {joined}"
    began = time.time()
    code, out = await _sh(session, cmd, limit)
    if code != 0 and not tests_not_runnable(code, out):
        # Confirm a failure once on identical code: pass-after-fail is flakiness,
        # which is neither proof nor a defect in the change. A confirmation that
        # cannot finish leaves the first, real failure standing.
        try:
            code2, _ = await _sh(session, cmd, limit)
        except Exception:  # noqa: BLE001 - the first failure is the evidence
            code2 = code
        if code2 == 0:
            _record_flaky(result, py_files, targets, f"pytest -x {' '.join(targets)} (E2B sandbox)", out, began)
            return result
    _record_pytest(result, code, out, py_files, targets, f"pytest -x {' '.join(targets)} (E2B sandbox)", began,
                   sandbox=True, broken=await _cannot_start(session, code, out))
    return result


async def final_checks(session: Any, root: Path, changed: list[str]) -> CheckOutcome:
    """The last test run before a company's pull request: in the sandbox, never on this server.

    The project's tests and ``conftest.py`` are its own code and could read this server's files.
    """
    py_files = [f for f in changed if f.endswith(".py") and (root / f).is_file()]
    if not py_files:
        return CheckOutcome()
    if not is_sandbox(session):
        return CheckOutcome(issues=["This project's tests may only run in a sandbox, and none was available."])
    try:
        outcome = await verify_in_sandbox(session, py_files)
        if not outcome.issues and any(r["status"] == "unavailable" for r in outcome.results):
            outcome.issues.append("The final tests could not run in the sandbox, so nothing shows that the change "
                                  "works: a test file has no test, or a dependency is missing.")
        return outcome
    except Exception as exc:  # noqa: BLE001 - without a result the change stays unproven
        log.warning("empirical verify: the final checks could not run: %s", exc)
        return CheckOutcome(issues=["The final tests could not run: the sandbox did not answer."])


def _record_flaky(result: CheckOutcome, files: list[str], targets: list[str], command: str,
                  out: str, began: float) -> None:
    result.issues.append(
        "Scoped tests are flaky: they failed, then passed on an identical re-run. "
        f"Neither run is evidence; stabilise the test.\n{out}"
    )
    result.record("unit:pytest", "unit", "untrusted", files=files + targets, command=command, exit_code=None,
                  output=out, reason="flaky: failed then passed on identical code", started=began, attempts=2)


def _pytest_covered_files(files: list[str], targets: list[str]) -> list[str]:
    """Changed Python files that this targeted pytest invocation actually selects."""
    target_paths = {str(Path(t)).replace("\\", "/").casefold() for t in targets}
    covered: list[str] = []
    for changed in files:
        normalized = str(Path(changed)).replace("\\", "/").casefold()
        prefix = f"test_{Path(changed).stem.casefold()}"
        if normalized in target_paths or any(Path(t).stem.casefold().startswith(prefix) for t in targets):
            covered.append(changed)
    return covered


def _record_pytest(result: CheckOutcome, code: int, out: str, files: list[str], targets: list[str],
                   command: str, began: float, *, sandbox: bool, broken: bool = False) -> None:
    where = " (in the sandbox)" if sandbox else ""
    kind = "sandbox tests" if sandbox else "tests"
    # Do not let one matched test make every changed module appear covered.
    # Targets are still recorded for evidence; only matched changed files count
    # as covered source files in the rule-49 gate.
    covered = _pytest_covered_files(files, targets) + targets
    if code == 0:
        result.checks.append(f"{command}: passed")
        result.record("unit:pytest", "unit", "passed", files=covered, command=command, exit_code=0,
                      output=out, started=began)
        log.info("empirical verify: %s passed (%s)", kind, " ".join(targets))
    elif broken:
        result.issues.append(
            f"The tests for this change cannot start{where}: an import or the test file itself is wrong. "
            f"Correct it so the tests run; import only modules and names that exist.\n{out}"
        )
        result.record("unit:pytest", "unit", "failed", files=covered, command=command, exit_code=code,
                      output=out, reason="the tests stop at import in the project's own code", started=began)
        log.info("empirical verify: %s cannot start (exit %s, %s)", kind, code, " ".join(targets))
    elif tests_not_runnable(code, out):
        result.notes.append(
            f"Tests could not run{where} (exit {code}); the environment may lack "
            "the project's dependencies. Not counted as evidence."
        )
        if not sandbox:
            result.issues.append(f"Scoped tests failed for this change:\n{out}")
        result.record("unit:pytest", "unit", "unavailable", files=covered, command=command, exit_code=code,
                      output=out, reason="tests could not run (collection or import error)", started=began)
        log.info("empirical verify: %s not runnable (exit %s)", kind, code)
    else:
        result.issues.append(f"Scoped tests failed for this change{where}:\n{out}")
        result.record("unit:pytest", "unit", "failed", files=covered, command=command, exit_code=code,
                      output=out, started=began)
        log.info("empirical verify: %s failed (exit %s, %s)", kind, code, " ".join(targets))


def _host_targets(root: Path, py_files: list[str]) -> list[str]:
    targets: list[str] = []
    for f in py_files:
        if Path(f).name.startswith("test_"):
            targets.append(f)
        else:
            targets.extend(str(p.relative_to(root)) for p in root.glob(f"tests/test_{Path(f).stem}*.py"))
    return list(dict.fromkeys(targets))


# Agent-written code runs during the host-side checks, so it gets no secrets:
# only what an interpreter needs to start, plus TESTING=true.
_CHECK_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "PYTHONPATH", "VIRTUAL_ENV", "TMPDIR", "SYSTEMROOT")


def check_env() -> dict[str, str]:
    """The environment for running agent-written code: no secrets and no live database address."""
    env = {k: os.environ[k] for k in _CHECK_ENV_KEYS if k in os.environ}
    env["TESTING"] = "true"
    return env


def verify_on_host(root: Path, py_files: list[str], env: dict[str, str]) -> CheckOutcome:
    """Byte-compile and run the scoped tests in the host workspace (blocking; run in a thread)."""
    result = CheckOutcome()
    limit = timeout_s()

    def run(argv: list[str]) -> tuple[int, str]:
        proc = subprocess.run(  # nosec B603 - fixed interpreter argv, list form (no shell)
            argv, cwd=root, capture_output=True, text=True, timeout=limit, env=env,
        )
        return proc.returncode, (proc.stdout + proc.stderr)[-4000:]

    began = time.time()
    stage = "static"
    try:
        code, out = run([sys.executable, "-I", "-m", "py_compile", *py_files])
        if code != 0:
            result.issues.append(f"Changed files fail to byte-compile:\n{out}")
            result.record("static:py_compile", "static", "failed", files=py_files, command="py_compile",
                          exit_code=code, output=out, started=began)
            return result
        result.record("static:py_compile", "static", "passed", files=py_files, command="py_compile",
                      exit_code=0, started=began)
        targets = _host_targets(root, py_files)
        if not targets:
            result.record("unit:pytest", "unit", "not_run", files=py_files,
                          reason="no tests/test_<module>*.py matches the changed files")
            return result
        stage, began = "unit", time.time()
        argv = [sys.executable, "-m", "pytest", "-x", "-q", *targets]
        code, out = run(argv)
        if code != 0 and not tests_not_runnable(code, out):
            try:
                code2, _ = run(argv)
            except (subprocess.TimeoutExpired, OSError):
                code2 = code  # the confirmation could not finish: the first failure stands
            if code2 == 0:
                _record_flaky(result, py_files, targets, f"pytest -x {' '.join(targets)}", out, began)
                return result
        _record_pytest(result, code, out, py_files, targets, f"pytest -x {' '.join(targets)}", began, sandbox=False)
    except subprocess.TimeoutExpired:
        result.issues.append(f"Empirical verification timed out after {limit}s.")
        result.record(f"{stage}:{'py_compile' if stage == 'static' else 'pytest'}", stage, "timed_out",
                      files=py_files, reason=f"timed out after {limit}s", started=began)
    except OSError as exc:
        log.debug("Empirical verification unavailable: %s", exc)
        result.record(f"{stage}:{'py_compile' if stage == 'static' else 'pytest'}", stage, "unavailable",
                      files=py_files, reason=f"could not start the check: {type(exc).__name__}", started=began)
    return result
