"""Pre-PR checks (agent/pr_gate.py) and how their result decides a task's outcome.

Regression for the first agent PRs on GitHub (2026-10-04): #1656 shipped a test
importing a module that was never written; #1658–#1660 were three root-level
async_queue.py files with no tests and no changelog, one per retry.
"""
from __future__ import annotations

from pathlib import Path

from agent.pr_gate import pr_blockers
from runtimes.adapters.delivery import assess_delivery


def _repo(tmp_path: Path, files: dict[str, str]) -> Path:
    for rel, body in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return tmp_path


_CL = "## [Unreleased]\n- entry\n"


def test_code_without_tests_or_changelog_is_blocked(tmp_path):
    root = _repo(tmp_path, {"async_queue.py": "X = 1\n"})
    blockers = pr_blockers(root, ["async_queue.py"])
    assert any("without tests" in b for b in blockers)
    assert any("changelog" in b for b in blockers)


def test_test_importing_a_missing_module_is_blocked(tmp_path):
    root = _repo(tmp_path, {"tests/test_bus.py": "from portfolio.message_bus import MessageBus\n\n"
                                                  "def test_x():\n    MessageBus()\n"})
    assert any("Tests fail" in b for b in pr_blockers(root, ["tests/test_bus.py"]))


def test_syntax_error_is_blocked(tmp_path):
    root = _repo(tmp_path, {"mod.py": "def broken(:\n"})
    assert pr_blockers(root, ["mod.py"])[0].startswith("Changed files do not compile")


def test_complete_change_passes(tmp_path):
    root = _repo(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/mod.py": "def add(a, b):\n    return a + b\n",
        "tests/test_mod.py": "from pkg.mod import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        "CHANGELOG.md": _CL, "docs/changelog.md": _CL,
    })
    changed = ["pkg/mod.py", "tests/test_mod.py", "CHANGELOG.md", "docs/changelog.md"]
    assert pr_blockers(root, changed) == []


def test_docs_only_change_needs_nothing(tmp_path):
    root = _repo(tmp_path, {"docs/guide.md": "# hi\n"})
    assert pr_blockers(root, ["docs/guide.md"]) == []


def _assess(**over):
    args = dict(did_work=True, output="r", auto_commit=True, task_type="portfolio_initiative",
                changed_files=["a.py"], commits=["c"], pr_url=None, judge_verdict="",
                pr_blockers=["Tests fail: x"])
    args.update(over)
    return assess_delivery(**args)


def test_blocked_pr_fails_with_the_reasons():
    out = _assess()
    assert out.success is False
    assert "pre-PR checks" in out.output and "Tests fail" in out.output


def test_opened_pr_with_failed_steps_goes_to_review_not_retry():
    out = _assess(did_work=False, pr_url="https://github.com/o/r/pull/9", pr_blockers=[])
    assert out.success is True and out.task_status == "in_review"
    assert "pull/9" in out.review_reason


async def test_runner_gates_only_the_files_its_applied_steps_changed(tmp_path):
    from agent.loop import AgentRunner

    _repo(tmp_path, {"async_queue.py": "X = 1\n"})
    runner = AgentRunner(ollama_base="http://localhost:1", workspace_root=str(tmp_path))
    steps = [
        {"status": "applied", "changed_files": ["async_queue.py"]},
        {"status": "failed", "changed_files": ["ignored.py"]},
    ]
    blockers = await runner._pr_blockers(steps)
    assert any("without tests" in b for b in blockers)
    assert await runner._pr_blockers([]) == []


# ── 2026-10-08: the gate saw only .py files (#1694, #1696, #1695, #1697) ──────

import subprocess  # noqa: E402  # nosec B404 - fixed git argv in a tmp repo

import pytest  # noqa: E402

from agent.models import AgentPlan, AgentStep  # noqa: E402
from agent.pr_gate import (  # noqa: E402
    judge_blockers,
    render_pr_body,
    resolve_base,
    review_diff,
    run_pr_gate,
)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(  # nosec B603 B607 - fixed git argv
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=root, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _based_repo(tmp_path: Path, before: dict[str, str], after: dict[str, str | None]) -> tuple[Path, str]:
    """A git repo whose first commit is ``before``; ``after`` is applied and committed on top."""
    _repo(tmp_path, before)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    for rel, body in after.items():
        if body is None:
            (tmp_path / rel).unlink()
        else:
            _repo(tmp_path, {rel: body})
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "agent")
    return tmp_path, base


_LINES = "".join(f"<p>line {i}</p>\n" for i in range(200))


def test_replay_1696_app_shell_rewrite_is_blocked(tmp_path):
    root, base = _based_repo(
        tmp_path,
        {"frontend/src/App.js": _LINES, "index.html": _LINES},
        {"frontend/src/App.js": "export default () => null;\n", "index.html": "<!doctype html>\n"},
    )
    report = run_pr_gate(root, ["frontend/src/App.js", "index.html"],
                         goal="Identify pages that lack internal links and add relevant internal links",
                         planned_files=["index.html"], base_ref=base)
    text = "\n".join(report.blockers)
    assert "Protected paths changed" in text and "frontend/src/App.js" in text
    assert "removes far more than it adds" in text and "index.html (-200/+1)" in text
    assert "plan did not name: frontend/src/App.js" in text


def test_replay_1694_root_text_files_need_a_changelog(tmp_path):
    root = _repo(tmp_path, {"llms.txt": "# x\n", "robots.txt": "Sitemap: /s.xml\n"})
    assert any("changelog" in b for b in run_pr_gate(root, ["llms.txt", "robots.txt"]).blockers)


def test_gutting_an_unprotected_file_is_blocked_unless_the_goal_asks(tmp_path):
    path = "frontend/src/v5/screens/Home.jsx"
    root, base = _based_repo(tmp_path, {path: _LINES}, {path: "x\n"})
    blocked = run_pr_gate(root, [path], goal="add a footer link", planned_files=[path], base_ref=base)
    assert any("removes far more" in b for b in blocked.blockers)
    asked = run_pr_gate(root, [path], goal="Remove the legacy Home screen",
                        planned_files=[path], base_ref=base)
    assert not any("removes far more" in b for b in asked.blockers)


def test_deleting_a_file_is_blocked(tmp_path):
    root, base = _based_repo(tmp_path, {"svc/a.py": "X = 1\n"}, {"svc/a.py": None})
    report = run_pr_gate(root, ["svc/a.py"], goal="tidy svc", base_ref=base)
    assert any("svc/a.py (-1/+0, deleted)" in b for b in report.blockers)


def test_additive_change_passes_with_evidence(tmp_path):
    cl = "## [Unreleased]\n- entry\n"
    root, base = _based_repo(
        tmp_path,
        {"pkg/__init__.py": "", "pkg/mod.py": "def add(a, b):\n    return a + b\n",
         "CHANGELOG.md": "## [Unreleased]\n", "docs/changelog.md": "## [Unreleased]\n"},
        {"pkg/mod.py": "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n",
         "tests/test_mod.py": "from pkg.mod import sub\n\ndef test_sub():\n    assert sub(3, 1) == 2\n",
         "CHANGELOG.md": cl, "docs/changelog.md": cl},
    )
    changed = ["pkg/mod.py", "tests/test_mod.py", "CHANGELOG.md", "docs/changelog.md"]
    report = run_pr_gate(root, changed, goal="add sub", planned_files=["pkg/"], base_ref=base)
    assert report.ok, report.blockers
    joined = "\n".join(report.evidence)
    assert "nothing gutted" in joined and "1 passed" in joined
    assert "all changes inside the 1 planned path(s)" in joined


def test_files_outside_the_plan_are_blocked_but_tests_and_changelogs_are_not(tmp_path):
    root = _repo(tmp_path, {"a/x.txt": "1\n", "b/y.txt": "2\n"})
    changed = ["a/x.txt", "b/y.txt", "tests/test_x.py", "CHANGELOG.md"]
    blockers = run_pr_gate(root, changed, planned_files=["./a/x.txt"]).blockers
    assert any(b.startswith("Changed files the plan did not name: b/y.txt.") for b in blockers)


def test_model_config_change_runs_the_catalogue_guard_suite(tmp_path):
    root = _repo(tmp_path, {
        "config/models.yaml": "x: 1\n",
        "tests/test_one_model_catalogue.py": "def test_no_retired_ids():\n    assert False, 'retired id'\n",
    })
    blockers = run_pr_gate(root, ["config/models.yaml"]).blockers
    assert any("Tests fail" in b and "retired id" in b for b in blockers)


def test_frontend_change_without_node_modules_says_tests_were_not_run(tmp_path):
    root = _repo(tmp_path, {"frontend/src/v5/X.jsx": "export const X = 1;\n"})
    report = run_pr_gate(root, ["frontend/src/v5/X.jsx"])
    assert any("NOT run" in e for e in report.evidence)


def test_the_gate_protects_itself():
    from agent.pr_gate import PROTECTED_PATHS
    assert {"agent/pr_gate.py", "tests/test_agent_pr_gate.py"} <= set(PROTECTED_PATHS)


@pytest.mark.parametrize("judge,blocked", [
    ({"verdict": "APPROVED", "correctness": "PASS", "security": "PASS"}, False),
    ({"verdict": "APPROVED_WITH_CONDITIONS", "correctness": "WARN"}, False),
    ({"verdict": "REJECTED", "notes": "rewrote App.js"}, True),
    ({"verdict": "BLOCKED", "notes": "no output"}, True),
    ({"verdict": "APPROVED", "correctness": "FAIL"}, True),
    ({}, False),
])
def test_judge_blockers(judge, blocked):
    assert bool(judge_blockers(judge)) is blocked


def test_resolve_base_and_review_diff(tmp_path):
    root, base = _based_repo(tmp_path, {"a.txt": "1\n"}, {"a.txt": "2\n"})
    assert resolve_base(root, "master", 1) == base
    assert resolve_base(root, "master", 0) is None
    diff = review_diff(root, base)
    assert "-1" in diff and "+2" in diff
    assert review_diff(root, None) == "" and review_diff(root, "nope") == ""


def test_pr_body_carries_plan_evidence_and_verdict():
    plan = AgentPlan(goal="g", steps=[AgentStep(id=1, description="do it", files=["a.py"],
                                                type="edit", acceptance="test passes")])
    from agent.pr_gate import GateReport
    body = render_pr_body("g", plan, GateReport(evidence=["pytest tests/t.py: 1 passed"]),
                          {"verdict": "APPROVED", "correctness": "PASS", "security": "PASS"}, ["abcdef123"])
    assert "1. do it — `a.py` (done when: test passes)" in body
    assert "- pytest tests/t.py: 1 passed" in body and "verdict: APPROVED" in body and "`abcdef1`" in body


async def test_runner_sizes_and_scopes_against_the_plan(tmp_path):
    from agent.loop import AgentRunner

    root, _ = _based_repo(tmp_path, {"svc/a.txt": _LINES}, {"svc/a.txt": "gone\n", "svc/b.txt": "new\n"})
    runner = AgentRunner(ollama_base="http://localhost:1", workspace_root=str(root))
    plan = AgentPlan(goal="tweak a", steps=[AgentStep(id=1, description="d", files=["svc/a.txt"], type="edit")])
    steps = [{"status": "applied", "changed_files": ["svc/a.txt", "svc/b.txt"]}]
    blockers = await runner._pr_blockers(steps, plan, ["c1"])
    assert any("removes far more" in b for b in blockers)
    assert any("plan did not name: svc/b.txt" in b for b in blockers)
    brief = await runner._judge_brief(plan, steps, ["c1"])
    assert "Planned files: svc/a.txt" in brief and "+gone" in brief


# ── 2026-10-08: playbook artifacts — plan.md, REVIEW.md, protected feedback loop ──

def test_plan_artifact_is_a_reviewable_plan_file():
    from agent.pr_gate import plan_artifact

    plan = AgentPlan(goal="Add a footer link!", risks=["nav breaks"], steps=[
        AgentStep(id=1, description="edit footer", files=["web/footer.js"], type="edit", acceptance="link renders")])
    rel, body = plan_artifact(plan, "2026-10-08")
    assert rel == "docs/plans/agent/2026-10-08-add-a-footer-link.md"
    assert body.startswith("# Plan: Add a footer link!")
    assert "- `web/footer.js`" in body and "1. edit footer Done when: link renders" in body
    assert "- nav breaks" in body


def test_the_plan_file_is_outside_scope_and_changelog_checks(tmp_path):
    root = _repo(tmp_path, {"docs/plans/agent/x.md": "# Plan\n"})
    assert run_pr_gate(root, ["docs/plans/agent/x.md"], planned_files=["src/a.py"]).ok


def test_review_policy_is_read_and_truncated(tmp_path):
    from agent.pr_gate import review_policy

    assert review_policy(tmp_path) == ""
    (tmp_path / "REVIEW.md").write_text("x" * 5000)
    assert review_policy(tmp_path).endswith("(truncated)")


def test_assertions_removed_from_an_existing_test_block_the_pr(tmp_path):
    root, base = _based_repo(
        tmp_path,
        {"tests/test_a.py": "def test_a():\n    assert 1\n    assert 2\n"},
        {"tests/test_a.py": "def test_a():\n    assert 1\n"},
    )
    blockers = run_pr_gate(root, ["tests/test_a.py"], base_ref=base).blockers
    assert any("tests/test_a.py (assertions -1/+0, skips added: 0)" in b for b in blockers)


def test_jest_skip_in_an_existing_test_blocks_the_pr(tmp_path):
    path = "frontend/src/__tests__/x.test.js"
    root, base = _based_repo(tmp_path, {path: "test('a', () => { expect(1).toBe(1); });\n"},
                             {path: "test.skip('a', () => { expect(1).toBe(1); });\n"})
    assert any("skips added: 1" in b for b in run_pr_gate(root, [path], base_ref=base).blockers)


async def test_runner_commits_the_plan_and_shows_review_policy_to_the_judge(tmp_path):
    from agent.loop import AgentRunner

    root, _ = _based_repo(tmp_path, {"REVIEW.md": "## Passes\n- Bugs\n"}, {"a.txt": "1\n"})
    runner = AgentRunner(ollama_base="http://localhost:1", workspace_root=str(root))
    plan = AgentPlan(goal="tweak a", steps=[AgentStep(id=1, description="d", files=["a.txt"], type="edit")])
    shas = await runner._commit_plan_artifact(plan)
    assert len(shas) == 1
    assert "docs/plans/agent/" in _git(root, "show", "--name-only", "--format=", shas[0])
    brief = await runner._judge_brief(plan, [{"status": "applied"}], ["c"])
    assert "Review policy (REVIEW.md in this repository):" in brief and "- Bugs" in brief


async def test_runner_commits_without_any_git_identity(tmp_path, monkeypatch):
    """#1704: with no user.name/email anywhere, `git commit` exited 128 and the
    plan was silently left uncommitted; the runner now falls back to a bot identity."""
    from agent.loop import AgentRunner

    root, _ = _based_repo(tmp_path, {"a.txt": "0\n"}, {"a.txt": "1\n"})
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    # Forbid git guessing an identity from the hostname, so the result is host-independent.
    for key, value in {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.useConfigOnly",
                       "GIT_CONFIG_VALUE_0": "true"}.items():
        monkeypatch.setenv(key, value)
    for var in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(var, raising=False)
    runner = AgentRunner(ollama_base="http://localhost:1", workspace_root=str(root))
    plan = AgentPlan(goal="tweak a", steps=[AgentStep(id=1, description="d", files=["a.txt"], type="edit")])
    shas = await runner._commit_plan_artifact(plan)
    assert len(shas) == 1
    committer = subprocess.run(["git", "log", "-1", "--format=%cn <%ce>"], cwd=root,  # nosec B603 B607
                               check=True, capture_output=True, text=True).stdout.strip()
    assert committer == "Agency Bot <agency-bot@local-llm-server>"


def test_review_policy_without_changed_files_is_the_root_file_unchanged(tmp_path):
    from agent.pr_gate import review_policy

    (tmp_path / "REVIEW.md").write_text("root rules\n")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "REVIEW.md").write_text("pkg rules\n")
    assert review_policy(tmp_path) == "root rules\n"
    assert review_policy(tmp_path, changed_files=["top.py"]) == "root rules\n"


def test_review_policy_reads_folder_review_files_above_changed_files(tmp_path):
    from agent.pr_gate import review_policy

    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "REVIEW.md").write_text("root rules")
    (tmp_path / "a" / "REVIEW.md").write_text("a rules")
    (tmp_path / "a" / "b" / "REVIEW.md").write_text("b rules")
    policy = review_policy(tmp_path, changed_files=["a/b/x.py", "a/y.py"])
    assert policy == "### REVIEW.md\nroot rules\n\n### a/REVIEW.md\na rules\n\n### a/b/REVIEW.md\nb rules"
    # No root file: only the folder policies, still headed by path.
    (tmp_path / "REVIEW.md").unlink()
    assert review_policy(tmp_path, changed_files=["a/b/x.py"]).startswith("### a/REVIEW.md\na rules")


def test_review_policy_truncates_the_total_across_files(tmp_path):
    from agent.pr_gate import review_policy

    (tmp_path / "a").mkdir()
    (tmp_path / "REVIEW.md").write_text("r" * 30)
    (tmp_path / "a" / "REVIEW.md").write_text("a" * 30)
    policy = review_policy(tmp_path, max_chars=40, changed_files=["a/x.py"])
    assert policy.endswith("\n… (truncated)")
    assert len(policy) == 40 + len("\n… (truncated)")


def test_review_policy_ignores_paths_that_escape_the_root(tmp_path):
    from agent.pr_gate import review_policy

    root, outside = tmp_path / "repo", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "REVIEW.md").write_text("SECRET")
    (root / "link").symlink_to(outside, target_is_directory=True)
    changed = ["../outside/x.py", str(outside / "x.py"), "link/x.py", "~/x.py"]
    assert review_policy(root, changed_files=changed) == ""


async def test_judge_brief_includes_the_folder_review_policy_of_changed_files(tmp_path):
    from agent.loop import AgentRunner

    root, _ = _based_repo(tmp_path, {"REVIEW.md": "root\n", "pkg/REVIEW.md": "pkg rule\n"}, {"pkg/a.txt": "1\n"})
    runner = AgentRunner(ollama_base="http://localhost:1", workspace_root=str(root))
    plan = AgentPlan(goal="tweak", steps=[AgentStep(id=1, description="d", files=["pkg/a.txt"], type="edit")])
    brief = await runner._judge_brief(plan, [{"status": "applied", "changed_files": ["pkg/a.txt"]}], ["c"])
    assert "### pkg/REVIEW.md\npkg rule" in brief


def test_a_line_ending_rewrite_does_not_hide_the_change(tmp_path):
    """Production 2026-12-24: a CRLF file came back as 451 changed lines and the real edit was cut off."""
    from agent.empirical_verify import _sandbox_diff_cmd
    from agent.pr_gate import _Ctx, _numstat, worktree_diff

    def git(*args):
        subprocess.run(  # nosec B603 B607 - fixed git argv in a tmp repo
            ["git", "-c", "core.autocrlf=false", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "core.autocrlf", "false")
    (tmp_path / "a.py").write_bytes(b"".join(b"x%d = 1\r\n" % n for n in range(400)))
    git("add", "-A")
    git("commit", "-qm", "base")
    (tmp_path / "a.py").write_bytes(b"".join(b"x%d = 1\n" % n for n in range(400)) + b"new = 2\n")
    for diff in (review_diff(tmp_path, "HEAD"), worktree_diff(tmp_path, ["a.py"])):
        assert "+new = 2" in diff and "-x0 = 1" not in diff
    assert "--ignore-cr-at-eol" in _sandbox_diff_cmd(object())
    ctx = _Ctx.__new__(_Ctx)
    ctx.root, ctx.base_ref, ctx.changed = tmp_path, "HEAD", ["a.py"]
    assert _numstat(ctx) == {"a.py": (1, 0)}


def test_the_server_can_run_the_tests_the_gate_asks_for():
    """Production 2026-12-24: an approved change was refused with "No module named pytest"."""
    listed = (Path(__file__).resolve().parents[1] / "backend" / "requirements.txt").read_text(encoding="utf-8")
    assert all(f"\n{name}>=" in listed for name in ("pytest", "pytest-asyncio", "pytest-timeout"))


def test_agent_written_tests_never_see_the_live_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("MONGO_URL", "mongodb://live.example")
    test = tmp_path / "tests" / "test_env.py"
    test.parent.mkdir()
    test.write_text("import os\n\ndef test_env():\n    assert 'MONGO_URL' not in os.environ\n", encoding="utf-8")
    assert not any("Tests fail" in b for b in pr_blockers(tmp_path, ["tests/test_env.py"]))


@pytest.mark.parametrize("out,setup_fault", [
    ("python: No module named pytest\n", True), ("ModuleNotFoundError: No module named pytest_mock_x\n1 failed", False),
])
def test_only_a_missing_pytest_is_not_blamed_on_the_change(tmp_path, monkeypatch, out, setup_fault):
    from agent import pr_gate

    monkeypatch.setattr(pr_gate, "_run", lambda *a, **k: (1, out))
    ctx = pr_gate._Ctx.__new__(pr_gate._Ctx)
    ctx.root, ctx.changed, ctx.report = tmp_path, ["tests/test_a.py"], pr_gate.GateReport()
    monkeypatch.setattr(pr_gate, "_guard_tests", lambda ctx: ["tests/test_a.py"])
    pr_gate._check_python(ctx)
    assert ["setup fault" in b for b in ctx.report.blockers] == [setup_fault]


# 2026-12-31: 38 pull requests in four days with only a changelog line or a report

_NOTES = {"CHANGELOG.md": "x", "docs/changelog.md": "x", "docs/guide.md": "old"}
_NOTHING = "Nothing to merge"


@pytest.mark.parametrize("files", [
    ["CHANGELOG.md", "docs/changelog.md"],                      # 2302, 2338
    ["issue-2301-research-report.md"],                          # 2303
    ["documentation/ollama-compatibility.md"],                  # 2309
    ["weekly-ecoscan-2301-2026-12-21-to-2026-12-28.md"],        # 2314
    ["github/reports/issue-review-summary-2026-12-29.md"],      # 2315
    ["docs/trends/weekly-ecoscan-2026-W53.md"],                 # 2316
    ["evaluation_reports/paper_domain_overlap_20261215.md"],    # 2324
    ["OmniRUA_Evaluation_Report.md"],                           # 2328
    ["docs/plans/2301-routine-backlog-2026-W53.md"],            # 2329
    ["docs/PLAN-2301.md", "CHANGELOG.md", "docs/changelog.md"],  # 2330
    ["docs/spikes/drawerllm-evaluation.md"],                    # 2331
    ["docs/portfolio_evaluations/omnirua_evaluation.md"],       # 2335
    ["spike/REDKNOT-MLA-cross-prefix-deep-state-reuse.md"],     # 2342
])
def test_a_change_with_only_notes_or_reports_opens_no_pull_request(tmp_path, files):
    files = [*files, "docs/plans/agent/2026-12-28-x.md"]
    root, base = _based_repo(tmp_path, _NOTES, {f: "new" for f in files})
    assert any(b.startswith(_NOTHING) for b in run_pr_gate(root, files, base_ref=base).blockers)


@pytest.mark.parametrize("path", [
    "docs/backlog_schema.md",             # 2334, merged
    "docs/guide.md",                      # an existing document is corrected
    "tests/test_state.py",                # 2284, merged
    "frontend/public/home.html",          # 2270, merged
    "harness/skills/deploy/SKILL.md", "packages/new/README.md", "docs/planet-guide.md",
    ".openhands/microagents/new-runtime-guide.md", "docs/runbooks/review-autopilot.md", "CONTRIBUTING.md",
    "agents/personas/reviewer.md",
])
def test_a_change_to_the_product_or_its_documents_may_open_one(tmp_path, path):
    root, base = _based_repo(tmp_path, _NOTES, {path: "X = 1", "CHANGELOG.md": "y", "docs/changelog.md": "y"})
    report = run_pr_gate(root, [path, "CHANGELOG.md", "docs/changelog.md"], base_ref=base)
    assert not any(b.startswith(_NOTHING) for b in report.blockers)


def test_another_projects_repository_may_ask_for_a_report(tmp_path):
    root, base = _based_repo(tmp_path, _NOTES, {"audit-report.md": "new"})
    assert run_pr_gate(root, ["audit-report.md"], base_ref=base, project_rules=False).ok


def test_a_document_that_was_put_back_does_not_count_as_a_change(tmp_path):
    root, base = _based_repo(tmp_path, {**_NOTES, "docs/guide.md": "old"}, {"CHANGELOG.md": "y", "docs/changelog.md": "y"})
    files = ["docs/guide.md", "CHANGELOG.md", "docs/changelog.md"]  # one step edited the guide, a later one restored it
    assert any(b.startswith(_NOTHING) for b in run_pr_gate(root, files, base_ref=base).blockers)
