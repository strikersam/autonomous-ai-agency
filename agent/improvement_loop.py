"""agent/improvement_loop.py — Continuous Improvement Engine

Background scanner that detects issues (failing tests, FIXME markers, missing
coverage) and dispatches repair tasks via the AgentScheduler.

Flow:
    ImprovementLoop.start()
      → _scan_cycle() every SCAN_INTERVAL_HOURS
        → scan_for_issues()      — detect problems
        → _register_issue()      — persist to state file
        → _on_task(...)          — create a scheduled fix job
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Callable

from agent import improvement_state_durable

log = logging.getLogger("qwen-proxy")

_REPO_ROOT = Path(__file__).parent.parent
_STATE_FILE = _REPO_ROOT / ".claude" / "state" / "improvement-state.json"

SCAN_INTERVAL_HOURS = int(os.environ.get("IMPROVEMENT_SCAN_INTERVAL_HOURS", "6"))
# Seconds after start before the first scan, so it does not join the boot rush.
BOOT_GRACE_SEC: float = 15 * 60
_MARKER_PATTERN = r"#[[:space:]]*(FIXME|TODO|HACK|XXX)[[:space:]]*[:(]"
# Not this repo's code: tests hold markers as fixtures, the rest is installed
# packages and the checkouts agents work in, which can sit inside the repo root.
_SCAN_EXCLUDED_DIRS = ("tests", ".venv", "venv", "site-packages", "node_modules",
                       "llm-task-*")
_GREP_LINE = re.compile(r"(.+?):(\d+):(.*)")  # a folder name may hold a colon
_MARKER_ID = "td_"    # start of the ids this scan gives to markers
_UNTESTED_ID = "mt_"  # and to modules without a test
# Reports made from the server's own log: the titles agent/log_monitor.py and
# agent/operational_incidents.py give them. A person's report has its own words.
_LOG_REPORT = re.compile(r"Backend (?:WARNING|ERROR|CRITICAL): |Recurring operational failure \(")
_LOG_REPORT_HOURS = 48
_CRITICAL_CRON = "* * * * *"    # fires within 60 s — for test failures
_LOW_CRON = "0 9 * * *"         # daily at 9 am — for low-priority issues


class IssueSeverity(str, Enum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class IssueCategory(str, Enum):
    TEST_FAILURE    = "test_failure"
    TODO_FIXME      = "todo_fixme"
    MISSING_TEST    = "missing_test"
    SECURITY        = "security"
    PERFORMANCE     = "performance"
    DOCUMENTATION   = "documentation"
    FEATURE_REQUEST = "feature_request"
    TREND           = "trend"
    QUICK_NOTE      = "quick_note"


@dataclass
class DetectedIssue:
    issue_id: str
    category: IssueCategory
    severity: IssueSeverity
    title: str
    description: str
    file_path: str | None = None
    line_number: int | None = None
    detected_at: str = field(default_factory=lambda: _now())
    task_id: str | None = None
    resolved: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_instruction(self) -> str:
        parts = [
            f"Fix the following {self.category.value} issue in the local-llm-server codebase.",
            f"\n**Issue:** {self.title}",
            f"**Severity:** {self.severity.value}",
            f"**Description:** {self.description}",
        ]
        if self.file_path:
            parts.append(f"**File:** {self.file_path}")
        if self.line_number:
            parts.append(f"**Line:** {self.line_number}")
        parts += [
            "\nPlease:",
            "1. Investigate the issue thoroughly.",
            "2. Make the minimum necessary code changes to fix it.",
            "3. Add a regression test when applicable.",
            "4. Update docs/changelog.md under [Unreleased].",
        ]
        return "\n".join(parts)

    def to_github_issue_body(self, *, full_traceback: str = "", git_context: str = "") -> str:
        """Build a rich, structured GitHub issue body with actionable context.

        Unlike the plain to_instruction(), this method produces a detailed
        issue body suitable for human/agent triage, including per-test
        tracebacks, git blame hints, and fix suggestions.
        """
        sections = [
            f"## Auto-Detected Issue: {self.title}",
            "",
            f"**Category:** `{self.category.value}`",
            f"**Severity:** `{self.severity.value}`",
            f"**Detected at:** {self.detected_at}",
            "",
        ]
        if self.file_path:
            sections.append(f"**File:** `{self.file_path}`")
        if self.line_number:
            sections.append(f"**Line:** {self.line_number}")
        sections.append("")

        if full_traceback:
            sections.append("### Failure Traceback")
            sections.append("```")
            sections.append(full_traceback[:8000])
            sections.append("```")
            sections.append("")

        sections.append("### Description")
        sections.append(self.description)
        sections.append("")

        if self.file_path:
            sections.append("### Suggested Investigation")
            sections.append(f"1. Read `{self.file_path}` to understand the failing code")
            sections.append(f"2. Run `pytest -x --tb=long {self.file_path}` to reproduce the failure")
            sections.append("3. Fix the implementation, not the test expectations")
            sections.append("4. Never skip or mock tests to hide failures")
            sections.append("5. Update `docs/changelog.md` under `[Unreleased] ### Fixed`")
            sections.append("")

        if git_context:
            sections.append("### Recent Changes to Affected Files")
            sections.append("```")
            sections.append(git_context[:2000])
            sections.append("```")
            sections.append("")

        sections.append("_Auto-detected by the ImprovementLoop scanner._")
        return "\n".join(sections)


@dataclass
class ImprovementLoopState:
    last_scan: str | None = None
    scan_count: int = 0
    issues_detected: int = 0
    issues_resolved: int = 0
    active_issues: list[dict] = field(default_factory=list)
    resolved_issues: list[dict] = field(default_factory=list)
    last_test_run: str | None = None
    last_test_result: str | None = None  # "pass" | "fail" | "error"
    failing_tests: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class ImprovementLoop:
    """Background scanner and task dispatcher for continuous codebase improvement.

    Usage::

        loop = ImprovementLoop(on_task=scheduler.create)
        loop.start()
        status = loop.get_status()
    """

    def __init__(
        self,
        *,
        repo_root: Path = _REPO_ROOT,
        on_task: Callable[..., Any] | None = None,
        scan_interval_hours: int = SCAN_INTERVAL_HOURS,
    ) -> None:
        self._repo_root = repo_root
        self._on_task = on_task
        self._interval = scan_interval_hours * 3600
        self._state = self._load_state()
        self._lock = threading.Lock()
        self._seen: dict[str, str] = {}  # issue id → when its failure was last logged; see note_seen()
        # The server loop the durable copy is written through (None outside the server).
        self._main_loop = improvement_state_durable.current_loop()
        self._hydrated = False
        self._running = False
        self._thread: threading.Thread | None = None

    # ── Public API ────────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._loop, name="improvement-loop", daemon=True
        )
        self._thread.start()
        log.info("ImprovementLoop started (interval=%dh)", self._interval // 3600)

    def stop(self) -> None:
        self._running = False
        log.info("ImprovementLoop stopping")

    def trigger_scan(self) -> list[DetectedIssue]:
        """Run a scan immediately (blocking). Returns newly detected issues."""
        self._hydrate()
        return self._scan_cycle()

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return self._state.as_dict()

    def set_on_task(self, callback: Callable[..., Any] | None) -> None:
        self._on_task = callback

    def note_seen(self, issue_id: str) -> None:
        """A logged failure occurred again. Called while logging, so it takes no lock and does no I/O."""
        self._seen[issue_id] = _now()

    def _store_seen(self) -> None:
        """Keep the times from :meth:`note_seen` with the listed problems, so they survive a restart."""
        seen, self._seen = self._seen, {}
        with self._lock:
            again = [i for i in self._state.active_issues if i.get("issue_id") in seen]
            for issue in again:
                issue["last_seen_at"] = seen[issue["issue_id"]]
            if again:
                self._save_state()

    def register_external_issue(self, issue: DetectedIssue) -> bool:
        """Register + schedule a fix for an issue detected outside the scan cycle.

        Shared entry point for external intake sources (inbound GitHub issue
        triage, session-retrospective friction clusters) so they reuse the
        same dedup, persistence, and fix-dispatch path as scanner-detected
        issues instead of maintaining a second issue pipeline. Returns False
        if the issue (by title) is already tracked.
        """
        if not self._filter_new_issues([issue]):
            return False
        self._register_issue(issue)
        self._schedule_fix(issue)
        with self._lock:
            self._state.issues_detected += 1
            self._save_state()
        return True

    def mark_resolved(self, issue_id: str) -> bool:
        with self._lock:
            for issue in self._state.active_issues:
                if issue.get("issue_id") == issue_id:
                    issue["resolved"] = True
                    self._state.resolved_issues.append(issue)
                    self._state.active_issues = [
                        i for i in self._state.active_issues
                        if i.get("issue_id") != issue_id
                    ]
                    self._state.issues_resolved += 1
                    self._save_state()
                    return True
        return False

    # ── Internal ──────────────────────────────────────────────────────────────

    def _hydrate(self) -> None:
        """Merge in the durable copy once, so a fresh container remembers its issues.

        Runs on the scan thread. On the server loop's own thread it does nothing
        (the read would block the loop) and leaves hydration for the scan thread.
        """
        if self._hydrated or improvement_state_durable.current_loop() is self._main_loop is not None:
            return
        self._hydrated = True
        durable = improvement_state_durable.load(self._main_loop)
        if not durable:
            return
        with self._lock:
            merged = improvement_state_durable.merge(self._state.as_dict(), durable)
            valid = set(ImprovementLoopState.__dataclass_fields__)
            self._state = ImprovementLoopState(**{k: v for k, v in merged.items() if k in valid})
            self._save_state()
        log.info("ImprovementLoop: restored %d known issue(s) from the durable copy",
                 len(self._state.active_issues))

    def _loop(self) -> None:
        # Let the boot rush (warm-up, runtime probes, the CEO's first cycle) finish
        # first: on a 0.15 vCPU instance it all competed for the same CPU.
        if not self._wait(BOOT_GRACE_SEC):
            return
        self._hydrate()
        while self._running:
            try:
                self._scan_cycle()
            except Exception as exc:
                log.error("ImprovementLoop scan error: %s", exc)
            # A restart forgets the times of logged failures, so they are stored more often than a scan runs.
            for _ in range(max(1, self._interval // 3600)):
                time.sleep(min(3600, self._interval))
                try:
                    self._store_seen()
                except Exception as exc:
                    log.error("ImprovementLoop: could not store when failures were seen: %s", exc)

    def _wait(self, seconds: float) -> bool:
        """Sleep up to *seconds* in short steps; False once the loop was stopped."""
        end = time.monotonic() + seconds
        while self._running and time.monotonic() < end:
            time.sleep(min(5.0, max(0.0, end - time.monotonic())))
        return self._running

    def _scan_cycle(self) -> list[DetectedIssue]:
        log.info("ImprovementLoop: starting scan cycle")
        self._retire_solved_findings()
        issues: list[DetectedIssue] = []
        issues.extend(self._scan_test_failures())
        issues.extend(self._scan_todo_fixme())
        issues.extend(self._scan_missing_tests())
        issues.extend(self._scan_security())

        new_issues = self._filter_new_issues(issues)
        for issue in new_issues:
            self._register_issue(issue)
            self._schedule_fix(issue)

        with self._lock:
            self._state.last_scan = _now()
            self._state.scan_count += 1
            self._state.issues_detected += len(new_issues)
            self._save_state()

        log.info("ImprovementLoop: scan complete — %d new issues", len(new_issues))
        return new_issues

    def _scan_test_failures(self) -> list[DetectedIssue]:
        if not _test_scan_enabled():
            return []
        try:
            result = subprocess.run(  # nosec
                ["python", "-m", "pytest", "--tb=short", "-q", "--no-header"],
                capture_output=True,
                text=True,
                cwd=str(self._repo_root),
                timeout=120,
            )
            output = result.stdout + result.stderr
            with self._lock:
                self._state.last_test_run = _now()
                self._state.last_test_result = "pass" if result.returncode == 0 else "fail"

            if result.returncode == 0:
                with self._lock:
                    self._state.failing_tests = []
                return []

            failing = [
                line[7:].split(" - ")[0].strip()
                for line in output.splitlines()
                if line.startswith("FAILED ")
            ]
            with self._lock:
                self._state.failing_tests = failing[:20]

            issues: list[DetectedIssue] = []
            for test in failing[:5]:
                test_file = test.split("::")[0] if "::" in test else None

                # Capture per-test full traceback for rich context
                full_traceback = ""
                git_context = ""
                try:
                    tb_result = subprocess.run(  # nosec
                        ["python", "-m", "pytest", test, "--tb=long", "-q", "--no-header"],
                        capture_output=True,
                        text=True,
                        cwd=str(self._repo_root),
                        timeout=60,
                    )
                    full_traceback = (tb_result.stdout + tb_result.stderr)[:8000]
                except Exception:
                    log.debug("Could not capture per-test traceback for %s", test)

                # Capture git log for the test file to help identify recent regressions
                if test_file:
                    try:
                        git_log = subprocess.run(  # nosec
                            ["git", "log", "--oneline", "-5", "--", test_file],
                            capture_output=True,
                            text=True,
                            cwd=str(self._repo_root),
                            timeout=10,
                        )
                        if git_log.returncode == 0 and git_log.stdout.strip():
                            git_context = git_log.stdout.strip()
                    except Exception:
                        log.debug("Could not capture git log for %s", test_file)

                description_parts = [
                    f"The test `{test}` is currently failing.",
                    "",
                ]
                if full_traceback:
                    description_parts.append(
                        f"**Full traceback:**\n```\n{full_traceback}\n```"
                    )
                else:
                    description_parts.append(
                        f"**Suite output:**\n```\n{output[:2000]}\n```"
                    )
                if git_context:
                    description_parts.append(
                        f"\n**Recent commits touching this file:**\n```\n{git_context}\n```"
                    )

                issues.append(DetectedIssue(
                    issue_id="tf_" + secrets.token_hex(4),
                    category=IssueCategory.TEST_FAILURE,
                    severity=IssueSeverity.HIGH,
                    title=f"Failing test: {test}",
                    description="\n".join(description_parts),
                    file_path=test_file,
                ))
            return issues
        except subprocess.TimeoutExpired:
            log.warning("ImprovementLoop: pytest timed out")
        except Exception as exc:
            log.warning("ImprovementLoop: test scan error: %s", exc)
        return []

    def _scan_todo_fixme(self) -> list[DetectedIssue]:
        try:
            result = subprocess.run(  # nosec
                # Comment markers only: a hash, the marker word, then a colon or
                # an opening parenthesis. Matching the bare word flagged the
                # TODO_FIXME enum, docstrings and this regex itself: on 2026-10-15
                # every one of the 9 markers filed was one of those, and their
                # fix tasks could only fail. tests/ holds markers as fixtures.
                ["grep", "-rn", "--include=*.py", *(f"--exclude-dir={d}" for d in _SCAN_EXCLUDED_DIRS),
                 "-E", _MARKER_PATTERN, "."],
                capture_output=True,
                text=True,
                cwd=str(self._repo_root),
                timeout=30,
            )
            issues = []
            for line in result.stdout.splitlines()[:10]:
                found = _GREP_LINE.match(line)
                if not found:
                    continue
                file_path, line_num, content = found[1], found[2], found[3].strip()
                issues.append(DetectedIssue(
                    issue_id=_MARKER_ID + secrets.token_hex(4),
                    category=IssueCategory.TODO_FIXME,
                    severity=IssueSeverity.MEDIUM,
                    title=f"Code marker in {file_path}:{line_num}",
                    description=f"Unresolved marker: `{content[:200]}`",
                    file_path=file_path,
                    line_number=int(line_num),
                ))
            return issues
        except Exception as exc:
            log.warning("ImprovementLoop: todo scan error: %s", exc)
        return []

    def _retire_solved_findings(self) -> None:
        """Resolve known markers, missing tests and logged errors that nothing would report now.

        The CEO reads the active list every cycle, so a finding that is never
        retired keeps producing new tasks about code that needs none.
        """
        tested = self._tested_modules()
        self._store_seen()
        for issue in self.get_status()["active_issues"]:
            try:
                # The id says who filed it: a person's report may carry any title.
                source, path = str(issue.get("issue_id", ""))[:3], issue.get("file_path")
                if not path:
                    if source in ("he_", "ops") and issue["issue_id"] not in self._seen and self._error_lapsed(issue):
                        self.mark_resolved(issue["issue_id"])
                        self._close_heal(str(issue.get("title")))
                    continue
                if source == _MARKER_ID:
                    stands = self._marker_stands(path, issue.get("line_number"))
                elif source == _UNTESTED_ID:
                    stands = (self._repo_root / path).exists() and Path(path).stem not in tested
                else:
                    continue
                if not stands:
                    self.mark_resolved(issue["issue_id"])
            except Exception as exc:  # one odd record must not stop the scan
                log.warning("ImprovementLoop: could not recheck a finding: %s", exc)

    @staticmethod
    def _error_lapsed(issue: dict) -> bool:
        """Whether a logged error stayed away for ``_LOG_REPORT_HOURS``; it is reported again if it returns.

        No scan can recheck a log line, so an error fixed on 2026-12-26 was still listed on
        2026-12-31 and the CEO had written some 30 tasks about it.
        """
        title = str(issue.get("title") or "")
        if not _LOG_REPORT.match(title):
            return False
        from agent.self_healing import get_self_healing_agent

        healer = get_self_healing_agent()
        # Operational failures never reach the healer; agent/log_monitor.py reports them to note_seen().
        seen = max(str(issue.get("detected_at") or ""), str(issue.get("last_seen_at") or ""),
                   healer.last_seen(title) if healer else "")
        oldest = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - _LOG_REPORT_HOURS * 3600))
        return bool(seen) and seen < oldest

    @staticmethod
    def _close_heal(title: str) -> None:
        """An open heal would swallow the error when it returns, so it ends with the entry."""
        from agent.self_healing import get_self_healing_agent

        healer = get_self_healing_agent()
        if healer:
            healer.close_quiet(title)

    def _tested_modules(self) -> set[str]:
        return {f.stem.replace("test_", "") for f in (self._repo_root / "tests").glob("test_*.py")}

    def _marker_stands(self, file_path: str, line_number: int | None) -> bool:
        """Whether the scan would still report a marker on this line."""
        folders = Path(file_path).parts[:-1]
        if any(fnmatch(part, skip) for part in folders for skip in _SCAN_EXCLUDED_DIRS):
            return False
        try:
            # Not read_text(): it breaks lines at a lone CR, grep does not.
            text = (self._repo_root / file_path).read_bytes().decode("utf-8", "replace")
        except FileNotFoundError:
            return False
        except OSError:
            return True
        lines = text.split("\n")
        if line_number is None or line_number > len(lines):
            return False
        return bool(re.search(_MARKER_PATTERN.replace("[[:space:]]", r"\s"), lines[line_number - 1]))

    def _scan_missing_tests(self) -> list[DetectedIssue]:
        try:
            existing = self._tested_modules()
            issues = []
            for py_file in self._repo_root.glob("*.py"):
                if py_file.stem.startswith("_") or py_file.stem in ("proxy", "conftest"):
                    continue
                if py_file.stem not in existing:
                    issues.append(DetectedIssue(
                        issue_id=_UNTESTED_ID + secrets.token_hex(4),
                        category=IssueCategory.MISSING_TEST,
                        severity=IssueSeverity.LOW,
                        title=f"No test coverage: {py_file.name}",
                        description=f"`{py_file.name}` has no test file in `tests/`.",
                        file_path=str(py_file.relative_to(self._repo_root)),
                    ))
            return issues[:5]
        except Exception as exc:
            log.warning("ImprovementLoop: missing-test scan error: %s", exc)
        return []

    def _scan_security(self) -> list[DetectedIssue]:
        try:
            from agent.security_scanner import SecurityScanner
            scanner = SecurityScanner(repo_root=self._repo_root)
            findings = scanner.run_all()
            issues = []
            for f in findings:
                sev = IssueSeverity.HIGH if f.severity == "high" else IssueSeverity.MEDIUM
                issues.append(DetectedIssue(
                    issue_id=f.finding_id,
                    category=IssueCategory.SECURITY,
                    severity=sev,
                    title=f.title,
                    description=f.description,
                    file_path=f.file_path,
                    line_number=f.line_number,
                ))
            return issues
        except Exception as exc:
            log.warning("ImprovementLoop: security scan error: %s", exc)
        return []

    def _filter_new_issues(self, issues: list[DetectedIssue]) -> list[DetectedIssue]:
        with self._lock:
            known = {i.get("title") for i in self._state.active_issues}
        return [i for i in issues if i.title not in known]

    def _register_issue(self, issue: DetectedIssue) -> None:
        with self._lock:
            self._state.active_issues.append(issue.as_dict())
            self._save_state()

    def _schedule_fix(self, issue: DetectedIssue) -> None:
        if not self._on_task:
            return
        # Use severity to pick cron (CRITICAL fires within 60s, LOW is daily).
        # run_once=True: the fix job self-deletes after executing once so stale
        # fix: schedules don't accumulate across cycles.
        cron = _CRITICAL_CRON if issue.severity in (IssueSeverity.CRITICAL, IssueSeverity.HIGH) else _LOW_CRON
        # Human-readable name so the schedule list is meaningful.
        short_title = issue.title[:50].strip()
        name = f"fix: {short_title} [{issue.category.value}]"
        try:
            self._on_task(
                name=name,
                cron=cron,
                instruction=issue.to_instruction(),
                run_once=True,
                tags=["auto-improvement", issue.category.value],
            )
            log.info("ImprovementLoop: scheduled fix for %s (%s)", issue.issue_id, issue.title)
        except Exception as exc:
            log.warning("ImprovementLoop: could not schedule fix for %s: %s", issue.issue_id, exc)

    def _state_file(self) -> Path:
        return self._repo_root / ".claude" / "state" / "improvement-state.json"

    def _load_state(self) -> ImprovementLoopState:
        try:
            data = json.loads(self._state_file().read_text())
            valid = {k for k in ImprovementLoopState.__dataclass_fields__}
            return ImprovementLoopState(**{k: v for k, v in data.items() if k in valid})
        except Exception:
            return ImprovementLoopState()

    def _save_state(self) -> None:
        sf = self._state_file()
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps(self._state.as_dict(), indent=2))
        # The file is wiped on every deploy; the durable copy is what survives it.
        improvement_state_durable.save(self._main_loop, self._state.as_dict())


# ── Singleton ─────────────────────────────────────────────────────────────────

_loop_instance: ImprovementLoop | None = None


def set_improvement_loop(instance: ImprovementLoop) -> None:
    global _loop_instance
    _loop_instance = instance


def get_improvement_loop() -> ImprovementLoop | None:
    return _loop_instance


def _test_scan_enabled() -> bool:
    """The live ``IMPROVEMENT_TEST_SCAN_ENABLED`` control; unreadable reads as off."""
    try:
        from packages.config import settings

        return bool(settings.improvement_test_scan_enabled)
    except Exception:  # noqa: BLE001 - never run the suite on a broken read
        return False


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
