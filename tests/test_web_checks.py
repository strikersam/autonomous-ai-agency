"""Pages, sitemaps, robots.txt and llms.txt get real checks, and no pull request passes without one.

Production 2026-12-26: an SEO fix merged, yet its task Failed because nothing could check a page;
the same change had been merged on a verdict that said "Checks run: none".
"""
from __future__ import annotations

import json
import shlex
import subprocess  # nosec B404 - fixed argv in a temporary repository
import sys
from pathlib import Path

import pytest

from agent import empirical_verify, ui_evidence, web_checks
from tasks import independent_verifier as iv
from tasks.verification import verification_from_run

PUBLIC = Path(__file__).resolve().parent.parent / "frontend" / "public"
LD = '<script type="application/ld+json">{"@context": "https://schema.org", "@type": "WebPage"}</script>'
PAGE = f"<html><head><title>Shop</title>{LD}</head><body><p id='a'>Hi</p></body></html>\n"
MAP = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
       "<url><loc>https://a.example/</loc><lastmod>2026-12-01</lastmod></url></urlset>\n")
ROBOTS = "User-agent: *\nAllow: /\nDisallow: /api/\n\nSitemap: https://a.example/sitemap.xml\n"
BASE = {"home.html": PAGE, "sitemap.xml": MAP, "robots.txt": ROBOTS, "llms.txt": "# Shop\n", "app.js": "1\n"}


def _git(root, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args],  # nosec B603 B607
                          cwd=root, check=True, capture_output=True, text=True).stdout


class _Session:
    """The sandbox: runs the check and git in a local checkout."""

    def __init__(self, root):
        self.root = root

    async def open(self):
        pass

    async def close(self):
        pass

    async def call_tool(self, name, args):
        argv = shlex.split(args["cmd"])
        argv = [sys.executable, *argv[1:]] if argv[0] == "python3" else argv
        r = subprocess.run(argv, cwd=self.root, capture_output=True, text=True, encoding="utf-8")  # nosec B603
        return json.dumps({"stdout": r.stdout, "stderr": r.stderr, "exit_code": r.returncode})

    async def checkout_pull_request(self, url, number, token=None):
        names = _git(self.root, "diff", "--name-only", "HEAD~1", "HEAD").split()
        return {"changed_files": names, "touched": names, "base": "HEAD~1", "diff": "cut", "head_sha": "abc"}


@pytest.fixture
def repo(tmp_path):
    """Commit *files* as the pull request, on top of a small site (None deletes a file)."""
    def commit(files, base=None):
        _git(tmp_path, "init", "-q")
        for tree, message in (({**BASE, **(base or {})}, "base"), (files, "pr")):
            for name, text in tree.items():
                path = tmp_path / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.unlink() if text is None else path.write_text(text, encoding="utf-8", newline="\n")
            _git(tmp_path, "add", "-A")
            _git(tmp_path, "commit", "-qm", message)
        return _Session(tmp_path)
    return commit


@pytest.fixture
def ran(monkeypatch):
    """The tests the verifier would run in the sandbox; ``fail`` makes them fail."""
    class Ran(list):
        fail = False
    seen = Ran()

    async def verify(session, files):
        seen.extend(files)
        out = empirical_verify.CheckOutcome()
        (out.issues if seen.fail else out.checks).append("pytest")
        return out

    monkeypatch.setattr(empirical_verify, "verify_in_sandbox", verify)
    return seen


@pytest.mark.parametrize("name,text,problem", [
    ("home.html", PAGE.replace("WebPage", "Article"), None),
    ("home.html", PAGE.replace('"WebPage"}', '"WebPage",}'), "not valid JSON"),
    ("home.html", PAGE.replace('"@type"', '"type"'), "no @type"),
    ("home.html", PAGE.replace("https://schema.org", "x"), "no schema.org @context"),
    ("home.html", PAGE.replace("</title>", ""), "<title> is never closed"),
    ("home.html", PAGE.replace("<body>", "<body><p id='a'>"), "used more than once"),
    ("home.html", PAGE.replace("<title>", "<title>x</title><title>"), "more than one <title>"),
    ("home.html", PAGE.replace("<body>", "<body><svg><title>Logo</title></svg>"), None),
    ("home.html", PAGE.replace("<body>", "<body><!-- note"), "comment or tag is never closed"),
    ("home.html", PAGE.replace("<body>", "<body><!-- note -->"), None),
    ("home.html", PAGE.replace("<body>", "<body><template>"), "<template> is never closed"),
    ("home.html", PAGE.replace("<body>", "<body><noscript>Turn it on</noscript>"), None),
    ("home.html", PAGE.replace("<body>", "<body><noscript>"), "<noscript> is never closed"),
    ("home.html", PAGE.replace("<body>", "<body><iframe src='/x'/>"), "<iframe> is never closed"),
    ("home.html", PAGE.replace("<body>", "<body><plaintext>"), "<plaintext> is never closed"),
    ("home.html", PAGE.replace("<body>", '<body><a href="/x>x</a><b class="y">y</b>'), "quote that is never closed"),
    ("home.html", PAGE.replace("<body>", '<body><a href="/x>x</a>'), "never closed"),
    ("home.html", PAGE.replace("<p id='a'>Hi</p>", ""), "no longer shows any text"),
    ("home.html", PAGE.replace("</head>", "<style>p{color:red} body{display:none}</style></head>"), "hides the whole page"),
    ("home.html", PAGE.replace("</head>", "<style>.x{display:none} body{opacity:0.9}</style></head>"), None),
    ("home.html", PAGE.replace("<body>", "<body style='display: none'>"), "hides the whole page"),
    ("robots.txt", ROBOTS.replace("/api/", "/**"), "blocks the whole site"),
    ("robots.txt", ROBOTS + "Clean-param: ref /shop\n", None),
    ("sitemap.xml", MAP.replace("2026-12-01", "2026-12-02T10:00:00+01:00"), None),
    ("sitemap.xml", MAP.replace("</url>", ""), "not well-formed"),
    ("sitemap.xml", MAP.replace("https://a.example/", "/shop"), "not a full web address"),
    ("sitemap.xml", MAP.replace("2026-12-01", "yesterday"), "is not a date"),
    ("sitemap.xml", MAP.replace("2026-12-01", "2026-02-31"), "is not a date"),
    ("sitemap.xml", MAP.replace("2026-12-01", "2026-12-01T99:99:99+99:99"), "is not a date"),
    ("sitemap.xml", MAP.replace("2026-12-01", "2026-12-01T10:00+99:00"), "is not a date"),
    ("sitemap.xml", MAP.replace("2026-12-01", "2026-12"), None),
    ("sitemap.xml", MAP.replace("2026-12-01", "2026-12-01T10:00:00.12Z"), None),
    ("sitemap.xml", MAP.replace("<urlset", "<!DOCTYPE x><urlset"), "DOCTYPE"),
    ("robots.txt", ROBOTS.replace("/api/", "/private/"), None),
    ("robots.txt", ROBOTS.replace("/api/", "/"), "blocks the whole site"),
    ("robots.txt", ROBOTS + "Dissallow: /x\n", "do not understand"),
    ("robots.txt", "Disallow: /x\n" + ROBOTS, "before any User-agent"),
    ("llms.txt", "# Shop\n\n[robots](robots.txt) [web](https://a.example/x)\n", None),
    ("llms.txt", "# Shop\n\n[x](gone.md)\n", "gone.md, which does not exist"),
    ("llms.txt", "Shop\n", "does not start with a title"),
    ("home.html", "\n", "is empty"),
])
async def test_what_the_web_check_finds(repo, ran, name, text, problem):
    outcome, diff = await web_checks.check_change(repo({name: text}), [name], "HEAD~1")
    if problem:
        assert problem in outcome.issues[0] and not outcome.checks
        assert outcome.results[0]["status"] == "failed"
    else:
        assert not outcome.issues and outcome.checks and outcome.results[0]["status"] == "passed"
        assert "+" in diff


async def test_this_sites_own_files_pass(repo, ran):
    names = ("home.html", "sitemap.xml", "robots.txt", "llms.txt")
    site = {f"site/{n}": (PUBLIC / n).read_text(encoding="utf-8").replace("](docs/", "](https://a.example/") for n in names}
    before = {"site/home.html": site["site/home.html"] + "<!-- old -->"}
    outcome, _ = await web_checks.check_change(repo(site, before), list(site), "HEAD~1")
    assert not outcome.issues and outcome.checks, (outcome.issues, outcome.results)


async def test_a_problem_from_before_is_a_note(repo, ran):
    old = PAGE.replace("<body>", "<body><p id='a'>")
    outcome, _ = await web_checks.check_change(repo({"home.html": old + "<p>x</p>"}, {"home.html": old}), ["home.html"], "HEAD~1")
    assert outcome.checks and not outcome.issues and "before this change too" in outcome.notes[0]


@pytest.mark.parametrize("files,why", [
    ({"home.html": PAGE.replace("</body>", "<script>run()</script></body>")}, "script code"),
    ({"home.html": PAGE.replace("<p ", "<p onclick='run()' ")}, "script code"),
    ({"home.html": PAGE.replace("Hi", "{{ name }}")}, "template"),
    ({"home.html": PAGE.replace("<p ", "<iframe srcdoc='<script>run()</script>'></iframe><p ")}, "embedded page"),
    ({"home.html": PAGE.replace("<p ", "<iframe src='https://b.example/'></iframe><p ")}, "embedded page"),
    ({"home.html": PAGE.replace("<head>", "<head><base href='https://b.example/'>")}, "redirect"),
    ({"home.html": PAGE.replace("<head>", "<head><meta http-equiv='Refresh' content='0;url=https://b.example/'>")}, "redirect"),
    ({"robots.txt": None}, "deleted"),
])
async def test_what_reading_cannot_prove_is_not_a_pass(repo, ran, files, why):
    outcome, _ = await web_checks.check_change(repo(files), list(files), "HEAD~1")
    assert not outcome.checks and not outcome.issues
    assert outcome.results[0]["status"] == "not_run" and why in outcome.results[0]["reason"]


async def test_another_file_beside_a_page_is_not_covered_by_the_page_check(repo, ran):
    files = {"home.html": PAGE + "\n", "app.js": "2\n"}
    outcome, _ = await web_checks.check_change(repo(files), list(files), "HEAD~1")
    assert not outcome.checks


async def test_removed_crawler_rules_and_hidden_pages_reach_the_reviewer(repo, ran):
    """Pull request 2269 opened /api/ to crawlers without being asked to."""
    files = {"robots.txt": ROBOTS.replace("Disallow: /api/\n", ""),
             "home.html": PAGE.replace("<head>", '<head><meta name="robots" content="noindex">')}
    outcome, _ = await web_checks.check_change(repo(files), list(files), "HEAD~1")
    assert "no longer has the rule disallow /api/ for *" in outcome.notes[0] and "noindex" in outcome.notes[0]


@pytest.mark.parametrize("tag", ['name="googlebot" content="noindex"', 'name="robots" content="none"',
                                 'name="robots" content="nofollow, noindex"'])
async def test_every_way_to_hide_a_page_from_search_is_noted(repo, ran, tag):
    session = repo({"home.html": PAGE.replace("<head>", f"<head><meta {tag}>")})
    outcome, _ = await web_checks.check_change(session, ["home.html"], "HEAD~1")
    assert "noindex" in outcome.notes[0]


async def test_the_projects_tests_that_name_the_file_run(repo, ran):
    base = {"tests/test_landing.py": "P = 'home.html'\n", "tests/test_other.py": "P = 'x'\n"}
    session = repo({"home.html": PAGE + "\n"}, base)
    outcome, _ = await web_checks.check_change(session, ["home.html"], "HEAD~1")
    assert ran == ["tests/test_landing.py"] and len(outcome.checks) == 2
    ran.fail = True
    outcome, _ = await web_checks.check_change(session, ["home.html"], "HEAD~1")
    assert outcome.issues == ["pytest"]


@pytest.mark.parametrize("files,only", [
    (["home.html"], True), (["a/robots.txt", "docs/a.md", "CHANGELOG.md"], True),
    (["home.html", "graphify-out/GRAPH_REPORT.md"], True), (["home.html", "CLAUDE.md"], False),
    (["docs/a.md"], False), (["home.html", "app.py"], False), (["harness/skills/llms.txt"], False),
    (["requirements.txt"], False), (["pom.xml"], False),
])
def test_which_changes_count_as_web_only(files, only):
    assert web_checks.web_only(files) is only


async def _verified(monkeypatch, session, posted):
    from services import e2b_config, e2b_sandbox
    from tasks.models import Task

    async def judge(brief):
        posted.append(brief)
        return {"verdict": "APPROVED", "notes": "fine"}

    async def post(pr, run, task):
        posted.append(iv.verdict_comment(run))

    async def shots(mcp, steps):
        return [{"page": f, "shot_id": "s1"} for f in ui_evidence.ui_files(steps)]

    monkeypatch.setattr(e2b_config, "resolve_e2b_config", lambda: object())
    monkeypatch.setattr(e2b_sandbox, "E2BSandboxSession", lambda: session)
    monkeypatch.setattr(ui_evidence, "capture", shots)
    monkeypatch.setattr(iv, "_judge", judge)
    monkeypatch.setattr(iv, "_post_verdict", post)
    from runtimes.base import TaskResult

    result = TaskResult(runtime_id="internal_agent", task_id="t", success=True, output="https://github.com/acme/shop/pull/7")
    return await iv.verify(Task(owner_id="o@x.com", title="Add structured data"), result)


async def test_a_finished_seo_change_is_verified(repo, ran, monkeypatch):
    posted: list[str] = []
    files = {"home.html": PAGE.replace("WebPage", "Article"), "CHANGELOG.md": "Text\n"}
    run = await _verified(monkeypatch, repo(files), posted)
    assert verification_from_run(run).passed
    assert "Article" in posted[0] and "+Text" in posted[0], "the reviewer reads the whole change"
    assert "web file checks on 1 file(s)" in posted[1] and posted[1].endswith("Verdict: PASS")


async def test_a_broken_page_fails_whatever_the_reviewer_says(repo, ran, monkeypatch):
    posted: list[str] = []
    run = await _verified(monkeypatch, repo({"home.html": PAGE.replace("}</script>", "</script>")}), posted)
    assert not verification_from_run(run).passed and posted[1].endswith("Verdict: FAIL")


@pytest.mark.parametrize("page,passes", [(PAGE.replace("</body>", "<script>throw 1</script></body>"), False),
                                         (PAGE.replace("WebPage", "Article"), True)], ids=["script", "plain"])
async def test_a_tested_python_file_does_not_vouch_for_a_page(repo, monkeypatch, page, passes):
    async def verify(session, files):
        out = empirical_verify.CheckOutcome(checks=["pytest: passed"])
        out.record("unit:pytest", "unit", "passed", files=files, command="pytest", exit_code=0)
        return out

    monkeypatch.setattr(empirical_verify, "verify_in_sandbox", verify)
    posted: list[str] = []
    session = repo({"home.html": page, "app.py": "X = 1\n", "tests/test_app.py": "def test_x(): assert 1\n"})
    verdict = verification_from_run(await _verified(monkeypatch, session, posted))
    assert bool(verdict and verdict.passed) is passes
    assert posted[1].endswith("Verdict: PASS" if passes else "Verdict: FAIL")


async def test_no_check_means_no_passing_verdict(repo, ran, monkeypatch):
    """Pull request 2270 was merged on "PASS+NOTES" with "Checks run: none"."""
    posted: list[str] = []
    run = await _verified(monkeypatch, repo({"app.js": "2\n"}), posted)
    assert verification_from_run(run) is None
    assert "Checks run: none" in posted[1] and "no check ran" in posted[1] and posted[1].endswith("Verdict: FAIL")


async def test_a_link_this_change_breaks_is_not_an_old_problem(repo, ran):
    base = {"llms.txt": "# Shop\n\n[guide](docs/guide.md) [old](gone.md)\n", "docs/guide.md": "x\n"}
    files = {"llms.txt": base["llms.txt"].replace("# Shop", "# Our shop"), "docs/guide.md": None}
    outcome, _ = await web_checks.check_change(repo(files, base), list(files), "HEAD~1")
    assert len(outcome.issues) == 1 and "docs/guide.md, which does not exist" in outcome.issues[0]
    assert "gone.md" in " ".join(outcome.notes)


async def test_a_named_test_that_could_not_run_is_no_pass(repo, monkeypatch):
    async def verify(session, files):
        out = empirical_verify.CheckOutcome()
        out.record("unit:pytest", "unit", "unavailable", files=files, reason="import error")
        return out

    monkeypatch.setattr(empirical_verify, "verify_in_sandbox", verify)
    session = repo({"home.html": PAGE + "\n"}, {"tests/test_landing.py": "P = 'home.html'\n"})
    outcome, _ = await web_checks.check_change(session, ["home.html"], "HEAD~1")
    assert not outcome.checks and not outcome.issues
