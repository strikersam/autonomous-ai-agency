"""Checks an agent's changes must pass before it may open a pull request.

The first agent PRs to reach GitHub (2026-10-04, #1656–#1660) were all red or
empty: a test importing a module that was never written, three root-level
``async_queue.py`` files with no tests, no changelog entry. CI caught them only
after a PR existed. This gate runs the same basic checks in the agent's own
clone first, and its findings go back into the task so the next attempt can
fix them.

The second wave (2026-10-06/07) showed the gate itself had a blind spot: it
only looked at ``.py`` files. #1694 shipped invented URLs in a root
``llms.txt``; #1696, asked to add internal links, replaced ``App.js`` with a
placeholder and cut 1,490 lines of ``index.html``. Both passed with zero
blockers. The checks below cover every changed file, compare the change with
the plan, and record what actually ran so the PR can carry the evidence
(docs/intent/2026-10-08-agent-pr-quality.md).
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import subprocess  # nosec B404 - fixed argv, list form, no shell
import sys
from dataclasses import dataclass, field
from pathlib import Path

from agent.empirical_verify import check_env

log = logging.getLogger("qwen-proxy")

_TEST_TIMEOUT_S = 300
CHANGELOGS = ("CHANGELOG.md", "docs/changelog.md")
PARITY_SCRIPT = "scripts/check_changelog_parity.py"

# Never changed by an agent PR: the security-sensitive modules of CLAUDE.md
# rule 15, the app shell, deploy/CI configuration, and this gate with its
# tests (an agent must not be able to weaken the check on its own work).
PROTECTED_PATHS: tuple[str, ...] = (
    "agent/tools.py", "agent/pr_gate.py", "tests/test_agent_pr_gate.py",
    "key_store.py", "proxy.py", "handlers/v3_auth.py", "packages/auth/*",
    "frontend/src/App.js", "frontend/src/AuthContext.js", "frontend/src/index.js",
    "frontend/index.html", "index.html",
    ".github/workflows/*", ".claude/hooks/*", ".claude/settings.json",
    "wrangler.jsonc", "netlify.toml", "render.yaml", "Dockerfile*",
)

# The part of that list that holds in any repository: what runs in CI, steers agents or deploys.
_PROTECTED_ANYWHERE: tuple[str, ...] = (
    ".github/workflows/*", ".claude/hooks/*", ".claude/settings.json",
    "wrangler.*", "netlify.toml", "render.yaml", "Dockerfile*",
    ".github/actions/*", ".gitlab-ci.yml", ".circleci/*", "azure-pipelines.yml", "Jenkinsfile", "vercel.json",
    "fly.toml", "Procfile", "*/Dockerfile*",
)

# Paths whose change does not need a changelog entry.
_NO_CHANGELOG = ("docs/*", ".claude/state/*", "graphify-out/*", "*.md")
# Paths a plan does not have to name.
_SCOPE_EXEMPT = (*CHANGELOGS, "graphify-out/*", ".claude/state/*", "docs/plans/agent/*")
# A new document with one of these words in its path is what a run found out, not a part of the product.
_REPORT_WORDS = re.compile(
    r"(?<![a-z])(report|evaluation|assessment|spike|research|findings|summary|review|(eco)?scan|trend|plan)s?(?![a-z])",
    re.I)
_DOCUMENT_NAMES = frozenset({"README.md", "SKILL.md", "CLAUDE.md", "AGENTS.md", "CONTRIBUTING.md", "SECURITY.md",
                             "CODE_OF_CONDUCT.md", "GOVERNANCE.md", "SUPPORT.md"})
# Documents that people or agents work with, whatever they are called.
_DOCUMENT_DIRS = ("agents/", "harness/", ".github/", ".claude/", ".openhands/",
                  "docs/runbooks/", "docs/adr/", "docs/product/")

# Suites that must pass whenever these paths change, whether or not the agent
# touched a test. The model catalogue tests are what caught #1695 and #1697
# re-adding retired model ids.
_GUARD_TESTS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        ("config/models.yaml", "config/llm/*", "packages/ai/brain_config.py",
         "packages/ai/cost_tracker.py", "router/*"),
        ("tests/test_one_model_catalogue.py", "tests/test_nvidia_default_model.py",
         "tests/test_model_router.py"),
    ),
)

# A file is "gutted" when it loses at least this many lines and more than
# twice what it gains. From #1696: App.js -62/+26, index.html -1490/+51.
_GUT_MIN_DELETED = 40
_REMOVAL_WORDS = re.compile(r"\b(delete|remove|drop|rewrite|replace|deprecate|move|rename)\b", re.I)
_JUDGE_REJECT = {"REJECTED", "BLOCKED"}


@dataclass
class GateReport:
    """Blockers stop the PR; evidence is every check that ran and how it ended."""

    blockers: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.blockers


@dataclass
class _Ctx:
    root: Path
    changed: list[str]
    goal: str
    planned: list[str] | None
    base_ref: str | None
    report: GateReport
    chosen: list[str] = field(default_factory=list)
    project_rules: bool = True
    run_code: bool = True


def _norm(path: str) -> str:
    return path.strip().replace("\\", "/").removeprefix("./").rstrip("/")


def _matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatch(path, p) for p in patterns)


def deploy_files(paths: list[str]) -> list[str]:
    """Those of *paths* that run in CI, steer agents or deploy: never an agent's to change, in any repository."""
    return [p for p in paths if _matches(_norm(p), _PROTECTED_ANYWHERE)]


def is_protected_path(path: str) -> bool:
    """Whether the gate refuses an agent's pull request in the agency's own repository that changes *path*."""
    return _matches(_norm(path), PROTECTED_PATHS)


def _is_test(path: str) -> bool:
    name = Path(path).name
    return name.startswith("test_") or "/tests/" in f"/{path}"


def _run(argv: list[str], root: Path, env: dict[str, str] | None = None) -> tuple[int, str]:
    try:
        proc = subprocess.run(  # nosec B603 - fixed interpreter argv, list form
            argv, cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=_TEST_TIMEOUT_S, env=env,
        )
    except subprocess.TimeoutExpired:
        return 1, f"timed out after {_TEST_TIMEOUT_S}s"
    except OSError as exc:
        return 127, f"could not run {argv[0]}: {exc}"
    # stdout last: callers read the final line (pytest's summary), and a plugin
    # warning on stderr must not displace it.
    return proc.returncode, (proc.stderr + proc.stdout)[-2000:]


def _last_line(out: str) -> str:
    lines = [ln.strip() for ln in out.strip().splitlines() if ln.strip()]
    return lines[-1][:200] if lines else "no output"


def _check_protected(ctx: _Ctx) -> None:
    paths = PROTECTED_PATHS if ctx.project_rules else _PROTECTED_ANYWHERE
    hit = [f for f in ctx.changed if _matches(f, paths)]
    if hit:
        ctx.report.blockers.append(
            "Protected paths changed: " + ", ".join(hit) + ". An agent PR may not change "
            "auth, the app shell, deploy/CI config or this gate; leave them untouched and "
            "say in the task result what a human needs to change there."
        )
    else:
        ctx.report.evidence.append("protected paths: none touched")


def _check_scope(ctx: _Ctx) -> None:
    if not ctx.planned:
        ctx.report.evidence.append("scope: plan named no files, not checked")
        return
    planned = {*ctx.planned, *ctx.chosen}

    def in_plan(path: str) -> bool:
        return any(path == p or path.startswith(p + "/") for p in planned)

    stray = [f for f in ctx.changed
             if not in_plan(f) and not _is_test(f) and not _matches(f, _SCOPE_EXEMPT)]
    if stray:
        ctx.report.blockers.append(
            "Changed files the plan did not name: " + ", ".join(stray[:10])
            + ". Revert them, or re-plan so the change is reviewed against what it touches."
        )
    else:
        ctx.report.evidence.append(f"scope: all changes inside the {len(planned)} planned path(s)")


def _is_new_report(ctx: _Ctx, path: str) -> bool:
    """A document this run created that only says what the run found, or lies outside docs/."""
    suffix = Path(path).suffix.lower()
    if suffix not in (".md", ".mdx", ".txt") or Path(path).name in _DOCUMENT_NAMES or path.startswith(_DOCUMENT_DIRS):
        return False
    if _run(["git", "cat-file", "-e", f"{ctx.base_ref}:{path}"], ctx.root)[0] == 0:
        return False
    return (suffix != ".txt" and not path.startswith("docs/")) or bool(_REPORT_WORDS.search(path))


def _put_back(ctx: _Ctx, path: str) -> bool:
    """A file that one step changed and a later one restored: the caller still lists it."""
    return (_run(["git", "cat-file", "-e", f"{ctx.base_ref}:{path}"], ctx.root)[0] == 0
            and _run(["git", "diff", "--quiet", ctx.base_ref or "", "--", path], ctx.root)[0] == 0)


def _check_changes_something(ctx: _Ctx) -> None:
    """Findings belong in the task result: a pull request with only notes has nothing to merge.

    From 2026-12-28 to 12-31 agents opened about 40 pull requests with just a changelog line or a
    report. Each passed every other check here, and a person had to close them.
    """
    if not ctx.base_ref:
        return
    if any(not _matches(f, _SCOPE_EXEMPT) and not _is_new_report(ctx, f) and not _put_back(ctx, f)
           for f in ctx.changed):
        ctx.report.evidence.append("content: changes more than notes and reports")
        return
    ctx.report.blockers.append(
        "Nothing to merge: the change is only a changelog entry, a plan or a report. Make the change to "
        "code, tests or existing documents that the task asks for. If it asks only for findings, or "
        "nothing needs to change, remove these files and give the findings in the task result."
    )


def _numstat(ctx: _Ctx) -> dict[str, tuple[int, int]] | None:
    rc, out = _run(["git", "diff", "--no-renames", "--ignore-cr-at-eol", "--numstat", ctx.base_ref or "", "--", *ctx.changed], ctx.root)
    if rc != 0:
        return None
    stats: dict[str, tuple[int, int]] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            stats[parts[2]] = (int(parts[0]), int(parts[1]))
    return stats


def _check_destructive(ctx: _Ctx) -> None:
    if not ctx.base_ref:
        return
    stats = _numstat(ctx)
    if stats is None:
        ctx.report.blockers.append(f"Could not diff against {ctx.base_ref}, so the size of the change is unknown.")
        return
    removal_asked = bool(_REMOVAL_WORDS.search(ctx.goal))
    gutted = []
    for path, (added, deleted) in sorted(stats.items()):
        deleted_file = not (ctx.root / path).exists()
        if deleted_file or (deleted >= _GUT_MIN_DELETED and deleted > 2 * added):
            if removal_asked and path in (ctx.planned or []):
                continue
            gutted.append(f"{path} (-{deleted}/+{added}{', deleted' if deleted_file else ''})")
    if gutted:
        ctx.report.blockers.append(
            "Change removes far more than it adds: " + ", ".join(gutted)
            + ". The goal did not ask for this removal; restore the existing code and make an additive change."
        )
    else:
        added = sum(a for a, _ in stats.values())
        deleted = sum(d for _, d in stats.values())
        ctx.report.evidence.append(f"size: +{added}/-{deleted} across {len(stats)} file(s), nothing gutted")


_SKIP_MARKERS = re.compile(
    r"pytest\.mark\.(skip|xfail)|pytest\.(skip|xfail)\(|unittest\.skip|"
    r"\b(it|test|describe)\.skip\(|\bx(it|describe|test)\("
)
_ASSERTION = re.compile(r"^\s*(assert\b|self\.assert|expect\()")


def _check_tests_not_weakened(ctx: _Ctx) -> None:
    """An agent must not weaken the checks on its own work (playbook: protect the loop)."""
    if not ctx.base_ref:
        return
    weakened: list[str] = []
    for path in (f for f in ctx.changed if _is_test(f) or ".test." in f):
        if _run(["git", "cat-file", "-e", f"{ctx.base_ref}:{path}"], ctx.root)[0] != 0:
            continue  # a new test file cannot weaken an existing check
        rc, out = _run(["git", "diff", "-U0", ctx.base_ref, "--", path], ctx.root)
        if rc != 0:
            continue
        lines = [ln for ln in out.splitlines() if ln[:1] in "+-" and ln[:3] not in ("+++", "---")]
        lost = sum(bool(_ASSERTION.match(ln[1:])) for ln in lines if ln[0] == "-")
        gained = sum(bool(_ASSERTION.match(ln[1:])) for ln in lines if ln[0] == "+")
        skips = sum(bool(_SKIP_MARKERS.search(ln)) for ln in lines if ln[0] == "+")
        if lost > gained or skips:
            weakened.append(f"{path} (assertions -{lost}/+{gained}, skips added: {skips})")
    if weakened:
        ctx.report.blockers.append(
            "Existing tests were weakened: " + ", ".join(weakened)
            + ". Fix the code, not the test; add new tests instead of loosening old ones."
        )


def _check_changelog(ctx: _Ctx) -> None:
    needs = [f for f in ctx.changed if not _is_test(f) and not _matches(f, _NO_CHANGELOG)
             and f not in CHANGELOGS]
    if not needs:
        return
    missing = [c for c in CHANGELOGS if c not in ctx.changed]
    if missing:
        ctx.report.blockers.append(
            "Behaviour change without a changelog entry: add the same entry under "
            f"'## [Unreleased]' in {' and '.join(CHANGELOGS)} (missing: {', '.join(missing)})."
        )
        return
    if ctx.run_code and (ctx.root / PARITY_SCRIPT).exists():
        rc, out = _run([sys.executable, PARITY_SCRIPT], ctx.root, check_env())
        if rc != 0:
            ctx.report.blockers.append(f"Changelog files differ (they must be byte-identical):\n{out}")
            return
    ctx.report.evidence.append("changelog: entry present in both files")


def _guard_tests(ctx: _Ctx) -> list[str]:
    picked: list[str] = []
    for paths, tests in _GUARD_TESTS:
        if any(_matches(f, paths) for f in ctx.changed):
            picked += [t for t in tests if (ctx.root / t).exists() and t not in picked]
    return picked


def _check_python(ctx: _Ctx) -> bool:
    """py_compile, then tests: the agent's own plus the guard suites. False stops the gate."""
    py = [f for f in ctx.changed if f.endswith(".py") and (ctx.root / f).exists()]
    source = [f for f in py if not _is_test(f)]
    tests = [f for f in py if _is_test(f)]
    if py:
        # -I: without it Python would load a py_compile.py or tokenize.py from the project itself
        rc, out = _run([sys.executable, "-I", "-m", "py_compile", *py], ctx.root, check_env())
        if rc != 0:
            ctx.report.blockers.append(f"Changed files do not compile:\n{out}")
            return False
        ctx.report.evidence.append(f"py_compile: {len(py)} file(s) OK")
    if source and not tests:
        ctx.report.blockers.append(
            "Code changed without tests: add or update tests/test_<module>.py "
            f"covering {', '.join(source[:5])}."
        )
    to_run = tests + [t for t in _guard_tests(ctx) if t not in tests]
    if to_run and ctx.run_code:
        rc, out = _run([sys.executable, "-m", "pytest", "-x", "-q", *to_run], ctx.root, check_env())
        if rc != 0 and re.search(r"No module named pytest\s*$", out):
            ctx.report.blockers.append("The tests could not run: pytest is not installed where the agency runs. "
                                       "That is a setup fault, not a fault in this change.")
        elif rc != 0:
            ctx.report.blockers.append(f"Tests fail:\n{out}")
        else:
            ctx.report.evidence.append(f"pytest {' '.join(to_run)}: {_last_line(out)}")
    return True


def _check_frontend(ctx: _Ctx) -> None:
    src = [f for f in ctx.changed if f.startswith("frontend/src/") and f.endswith((".js", ".jsx"))
           and (ctx.root / f).exists()]
    if not src:
        return
    frontend = ctx.root / "frontend"
    if not (frontend / "node_modules").is_dir():
        ctx.report.evidence.append(
            f"frontend: tests and build NOT run for {len(src)} file(s) (no frontend/node_modules in this clone)"
        )
        return
    env = {**check_env(), "CI": "true"}
    rel = [f.removeprefix("frontend/") for f in src]
    rc, out = _run(["npx", "vitest", "related", "--run", "--passWithNoTests", *rel], frontend, env)
    if rc != 0:
        ctx.report.blockers.append(f"Frontend tests fail:\n{out}")
        return
    ctx.report.evidence.append(f"frontend tests (related to {len(src)} file(s)): passed")
    rc, out = _run(["npm", "run", "build"], frontend, env)
    if rc != 0:
        ctx.report.blockers.append(f"Frontend build fails:\n{out}")
    else:
        ctx.report.evidence.append("frontend build: succeeded")


def run_pr_gate(
    root: str | Path,
    changed_files: list[str],
    *,
    goal: str = "",
    planned_files: list[str] | None = None,
    base_ref: str | None = None,
    chosen_files: list[str] | None = None,
    project_rules: bool = True,
    run_code: bool = True,
) -> GateReport:
    """Run every pre-PR check over ``changed_files`` and report blockers and evidence.

    ``planned_files`` enables the scope check and ``base_ref`` the size check;
    callers that pass neither get the original file-level checks only.
    ``chosen_files`` were picked by the executor where the plan had a placeholder:
    they are in scope, but only the plan can authorise removing a file.
    ``project_rules`` is False for another project's repository: this project's app files
    and its two changelogs mean nothing there.
    ``run_code`` is False when nothing of the project may run on this server (a company's repository):
    the caller then runs its tests in the sandbox.
    """
    changed = sorted({_norm(f) for f in changed_files if f.strip()})
    planned = sorted({_norm(f) for f in planned_files if f.strip()}) if planned_files else None
    chosen = [_norm(f) for f in chosen_files or [] if f.strip()]
    ctx = _Ctx(Path(root), changed, goal, planned, base_ref, GateReport(), chosen, project_rules, run_code)
    if not changed:
        return ctx.report
    _check_protected(ctx)
    _check_scope(ctx)
    if project_rules:
        _check_changes_something(ctx)
    _check_destructive(ctx)
    _check_tests_not_weakened(ctx)
    if _check_python(ctx):
        if run_code:
            _check_frontend(ctx)
        if project_rules:
            _check_changelog(ctx)
    if ctx.report.blockers:
        log.info("pr_gate: %d blocker(s) for %d changed file(s)", len(ctx.report.blockers), len(changed))
    return ctx.report


def pr_blockers(root: str | Path, changed_files: list[str], **kwargs: object) -> list[str]:
    """Reasons the change is not ready for a PR; empty when it may open one."""
    return run_pr_gate(root, changed_files, **kwargs).blockers  # type: ignore[arg-type]


def judge_blockers(judge: dict | None) -> list[str]:
    """A judge that rejected the diff, could not answer, or failed correctness blocks the PR."""
    if not judge:
        return []
    verdict = str(judge.get("verdict", "")).upper()
    failed = [k for k in ("correctness", "security") if str(judge.get(k, "")).upper() == "FAIL"]
    if verdict in _JUDGE_REJECT or failed:
        why = verdict if verdict in _JUDGE_REJECT else "FAIL on " + ", ".join(failed)
        return [f"The judge did not approve the diff ({why}): {str(judge.get('notes', ''))[:500]}"]
    return []


def resolve_base(root: str | Path, base_branch: str, n_commits: int) -> str | None:
    """The commit the agent's work started from: merge-base with origin/<base>, else HEAD~n."""
    root = Path(root)
    rc, head = _run(["git", "rev-parse", "HEAD"], root)
    if rc != 0:
        return None
    rc, mb = _run(["git", "merge-base", "HEAD", f"origin/{base_branch}"], root)
    if rc == 0 and mb.strip() and mb.strip() != head.strip():
        return mb.strip()
    if n_commits > 0:
        rc, sha = _run(["git", "rev-parse", "--verify", f"HEAD~{n_commits}"], root)
        if rc == 0:
            return sha.strip()
    return None


def review_diff(root: str | Path, base_ref: str | None, max_chars: int = 12000) -> str:
    """The unified diff the judge reviews, truncated to ``max_chars``.

    Line endings are ignored: an edit to a file stored with Windows ones rewrites every line, and the
    judge then saw only that rewrite, not the change (production 2026-12-24).
    """
    if not base_ref:
        return ""
    rc, _ = _run(["git", "rev-parse", "--verify", base_ref], Path(root))
    if rc != 0:
        return ""
    try:
        proc = subprocess.run(  # nosec B603 B607 - fixed git argv, list form
            ["git", "diff", "--ignore-cr-at-eol", "--stat", "--patch", base_ref], cwd=root,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError):
        return ""
    out = proc.stdout
    return out if len(out) <= max_chars else out[:max_chars] + f"\n… diff truncated ({len(out)} chars total)"


def worktree_diff(root: str | Path, paths: list[str], max_chars: int = 12000) -> str:
    """Uncommitted edits to *paths* against HEAD, new files included; "" outside git.

    Host runs often change files without committing (production 2026-10-15:
    every judge brief logged "git diff 0 chars"), so a commit-range diff is empty.
    """
    root = Path(root)
    safe = [p for p in paths if p and not p.startswith(("/", "~")) and ".." not in p.split("/")]
    if not safe or _run(["git", "rev-parse", "--verify", "HEAD"], root)[0] != 0:
        return ""
    out = _git_out(["git", "diff", "--ignore-cr-at-eol", "--relative", "--stat", "--patch", "HEAD", "--", *safe], root)
    untracked = _git_out(["git", "ls-files", "--others", "--exclude-standard", "--", *safe], root)
    for path in untracked.splitlines():
        out += _git_out(["git", "diff", "--no-index", "--", os.devnull, path], root)
    return out if len(out) <= max_chars else out[:max_chars] + f"\n… diff truncated ({len(out)} chars total)"


# Written by the runner itself before a step starts: the harness spec and the plan artifact.
_OWN_FILES = (":(exclude,top).agency", ":(exclude,top)docs/plans/agent")


def head_commit(root: str | Path) -> str:
    """The commit checked out in *root*; "" outside git."""
    return _git_out(["git", "rev-parse", "--verify", "-q", "HEAD"], Path(root)).strip()


def changes_since(root: str | Path, base: str, max_chars: int = 12000) -> str | None:
    """Everything that differs from commit *base*, committed or not; None when that could not be checked."""
    root = Path(root)
    if not base:
        return None
    try:
        proc = subprocess.run(  # nosec B603 B607 - fixed git argv, list form
            ["git", "diff", "--ignore-cr-at-eol", "--relative", "--stat", "--patch", base,
             "--", ".", *_OWN_FILES],
            cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=True,
        )
        new = subprocess.run(  # nosec B603 B607 - fixed git argv, list form
            ["git", "ls-files", "-z", "--others", "--exclude-standard", "--", ".", *_OWN_FILES], cwd=root,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=True,
        )
    except (subprocess.SubprocessError, OSError, UnicodeDecodeError):
        return None
    out = proc.stdout
    for path in filter(None, new.stdout.split("\0")):
        out += _git_out(["git", "diff", "--no-index", "--", os.devnull, path], root) or f"new file: {path}\n"
        if len(out) > max_chars:
            break
    return out.strip() if len(out) <= max_chars else out[:max_chars] + "\n… diff truncated"


# What tools leave behind, and local settings: never part of a change.
_LEFTOVER = re.compile(
    r"(^|/)(__pycache__|node_modules|htmlcov|\.(pytest|mypy|ruff)_cache|\.venv)/"
    r"|(^|/)(\.coverage(\.[^/]*)?|coverage\.xml|\.env(?![^/]*\.(example|sample|template|dist)$)[^/]*|[^/]+\.(pyc|log))$")


def left_out(root: str | Path) -> list[str]:
    """New files that no commit holds: only a command made them, so the pull request will not have them."""
    out = _git_out(["git", "ls-files", "-z", "--others", "--exclude-standard", "--", ".", *_OWN_FILES], Path(root))
    return [path for path in out.split("\0") if path and not _LEFTOVER.search(path)]


def uncommitted(root: str | Path, files: list[str]) -> list[str]:
    """Those of *files*, all committed before, whose content differs from the last commit."""
    if not files:
        return []
    out = _git_out(["git", "--literal-pathspecs", "diff", "--name-only", "-z", "--relative", "HEAD", "--", *files],
                   Path(root))
    return [path for path in out.split("\0") if path]


def text_at(root: str | Path, commit: str, path: str) -> str:
    """The content of *path* in *commit*; "" when it is not there."""
    return _git_out(["git", "show", f"{commit}:./{path}"], Path(root))


def _git_out(argv: list[str], root: Path) -> str:
    """Full stdout of a git command (``_run`` keeps only the tail); "" on error."""
    try:
        return subprocess.run(  # nosec B603 B607 - fixed git argv, list form
            argv, cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False,
        ).stdout
    except (subprocess.TimeoutExpired, OSError):
        return ""


_TASK_ID_FILE = re.compile(r"(^|/)task_[0-9a-f]{16}(\.[\w.]+)?$")


def placeholder_files(paths: list[str]) -> list[str]:
    """Changed files named after a task id: stubs made to look like progress.

    Production 2026-10-15: the judge approved ``tasks/task_4a47fb5d8ac50c34.py``,
    a "minimal valid task file" an agent wrote to make a timeout go away.
    """
    return [p for p in paths if _TASK_ID_FILE.search(str(p))]


def render_pr_body(
    goal: str,
    plan: object | None,
    report: GateReport | None,
    judge: dict | None,
    commits: list[str],
) -> str:
    """PR description carrying the evidence a reviewer needs: plan, checks run, verdict."""
    out = ["🤖 Automated PR created by AI Agent.", "", "## Goal", goal or "(none recorded)", ""]
    steps = list(getattr(plan, "steps", None) or [])
    if steps:
        out += ["## Plan"]
        for s in steps:
            files = f" — `{'`, `'.join(s.files)}`" if s.files else ""
            check = f" (done when: {s.acceptance})" if getattr(s, "acceptance", "") else ""
            out.append(f"{s.id}. {s.description}{files}{check}")
        out.append("")
    out += ["## Pre-PR checks (run in the agent's clone)"]
    out += [f"- {e}" for e in (report.evidence if report else [])] or ["- (no checks recorded)"]
    if judge:
        out += ["", "## Judge", f"- verdict: {judge.get('verdict', '?')}, correctness: "
                f"{judge.get('correctness', '?')}, security: {judge.get('security', '?')}"]
        if judge.get("notes"):
            out.append(f"- notes: {str(judge['notes'])[:800]}")
    out += ["", "## Commits"] + [f"- `{c[:7]}`" for c in commits]
    return "\n".join(out)


def review_policy(
    root: str | Path, max_chars: int = 4000, changed_files: list[str] | None = None
) -> str:
    """The target repository's REVIEW.md files, for the judge to review against.

    With ``changed_files``, a REVIEW.md in any folder above a changed file is read
    too, so a per-package policy is not ignored. Each file then gets a heading
    naming its path, root first and nearest last. With none of those present the
    output is the root file alone, unchanged. ``max_chars`` caps the total.
    """
    base = Path(root)
    try:
        found = [("REVIEW.md", (base / "REVIEW.md").read_text(encoding="utf-8"))]
    except OSError:
        found = []
    found += [(rel, text) for rel in _review_folders(changed_files or [])
              if (text := _read_inside(base, rel)) is not None]
    if not found:
        return ""
    if [rel for rel, _ in found] == ["REVIEW.md"]:
        text = found[0][1]
    else:
        text = "\n\n".join(f"### {rel}\n{body}" for rel, body in found)
    return text if len(text) <= max_chars else text[:max_chars] + "\n… (truncated)"


def _review_folders(changed_files: list[str]) -> list[str]:
    """REVIEW.md paths in the folders above each changed file, shallowest first."""
    folders: list[tuple[str, ...]] = []
    for name in changed_files:
        parts = tuple(p for p in str(name).replace("\\", "/").split("/") if p not in ("", "."))
        if not parts or str(name).startswith(("/", "~")) or ".." in parts:
            continue
        for depth in range(1, len(parts)):
            if parts[:depth] not in folders:
                folders.append(parts[:depth])
    folders.sort(key=lambda f: (len(f), f))
    return ["/".join(f) + "/REVIEW.md" for f in folders]


def _read_inside(root: Path, rel: str) -> str | None:
    """Text of ``root/rel`` if it is a file that resolves inside ``root`` (no symlink escape)."""
    try:
        path = (root / rel).resolve()
        path.relative_to(root.resolve())
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


PLAN_DIR = "docs/plans/agent"


def plan_artifact(plan: object, today: str) -> tuple[str, str]:
    """The plan as a committed file (playbook: plan.md joins the audit trail the PR is checked against)."""
    goal = str(getattr(plan, "goal", "") or "untitled")
    slug = re.sub(r"[^a-z0-9]+", "-", goal.lower()).strip("-")[:60].rstrip("-") or "plan"
    out = [f"# Plan: {goal}", "", f"Written by the agent on {today}; the PR is reviewed against it.", ""]
    steps = list(getattr(plan, "steps", None) or [])
    files = sorted({f for s in steps for f in s.files})
    out += ["## Files that change"] + ([f"- `{f}`" for f in files] or ["- (none named)"]) + [""]
    out += ["## Order of work"]
    for s in steps:
        done = f" Done when: {s.acceptance}" if getattr(s, "acceptance", "") else ""
        out.append(f"{s.id}. {s.description}{done}")
    risks = list(getattr(plan, "risks", None) or [])
    out += ["", "## Risks"] + ([f"- {r}" for r in risks] or ["- (none recorded)"])
    return f"{PLAN_DIR}/{today}-{slug}.md", "\n".join(out) + "\n"
