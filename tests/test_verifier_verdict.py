"""Merge gate for CLAUDE.md rule 49 (.github/scripts/verifier_verdict.py)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / ".github" / "scripts"))

import verifier_verdict as vv  # noqa: E402


HEAD, OLD = "a" * 40, "b" * 40


def _pr(body: str = "", author: str = "strikersam", labels: tuple[str, ...] = ()) -> dict:
    return {"body": body, "user": {"login": author}, "labels": [{"name": n} for n in labels], "head": {"sha": HEAD}}


def _c(body: str, login: str = "strikersam") -> dict:
    return {"body": body, "user": {"login": login}}


@pytest.mark.parametrize("text,expected", [
    ("Verdict: PASS", "PASS"),
    ("**Verdict: PASS+NOTES** — two notes", "PASS+NOTES"),
    ("- verdict - fail", "FAIL"),
    ("Add a line 'Verdict: PASS' to the PR body", None),
    ("> Verdict: PASS", None),  # a quoted verdict is not a new one
    ("```text\nVerdict: PASS\n```", None),  # an example in a code block
    ("~~~\nVerdict: FAIL\n~~~\nVerdict: PASS", "PASS"),
    ("The verifier passed", None),
    ("Verdict: PASS\n...\nVerdict: FAIL", "FAIL"),
])
def test_last_verdict(text, expected):
    assert vv.last_verdict(text) == expected


def test_missing_verdict_blocks():
    d = vv.decide(_pr("Implements the thing"), [], "strikersam")
    assert not d.ok and "no verifier verdict" in d.reason


def test_pass_in_body_allows():
    assert vv.decide(_pr(f"Verdict: PASS+NOTES {HEAD}"), [], "strikersam").ok


@pytest.mark.parametrize("text,ok", [
    (f"Verdict: PASS {HEAD}", True),
    (f"**Verdict: PASS+NOTES** `{HEAD}`", True),
    (f"Verified-head: {HEAD}\nVerdict: PASS", True),
    (f"Verdict: PASS {OLD}", False),                                  # code was pushed after the check
    ("Verdict: PASS", False),                                         # says nothing about the commit
    (f"Verdict: PASS {HEAD[:8]}", False),
    (f"Verdict: PASS {OLD}\n\nNot checked: {HEAD}", False),            # named, but not as the checked commit
    (f"Verdict: PASS {OLD}\n```\nVerified-head: {HEAD}\n```", False),  # an example
    (f"Verdict: FAIL {HEAD}\nVerdict: PASS {OLD}", False),
    (f"Verified-head: {HEAD}\nVerified-head: {OLD}\nVerdict: PASS", False),
    (f"Verified-head: {HEAD}\nVerdict: PASS {OLD}", False),            # the verdict line knows best
    (f"Verified-head: {OLD}\nVerdict: PASS {HEAD}", True),
])
def test_a_pass_counts_only_for_the_commit_it_names(text, ok):
    decision = vv.decide(_pr(), [_c(text)], "strikersam")
    assert decision.ok is ok
    assert ok or "commit" in decision.reason


def test_automatic_merging_refuses_a_verdict_line_about_another_commit():
    import autonomy_merge as am

    def bound(line):
        return am.bound_verdict([_c(f"Verified-head: {HEAD}\n{line}")], HEAD, {"strikersam"})

    assert bound("Verdict: PASS") == bound(f"Verdict: PASS {HEAD}") == "PASS"
    assert bound(f"Verdict: PASS {OLD}") is None


def test_the_latest_verdict_decides_also_when_it_is_about_an_older_commit():
    new, old = _c(f"Verdict: PASS {HEAD}"), _c(f"Verdict: PASS {OLD}")
    assert vv.decide(_pr(), [old, new], "strikersam").ok
    assert not vv.decide(_pr(), [new, old], "strikersam").ok  # the latest verdict decides, as before


def test_later_fail_comment_blocks():
    d = vv.decide(_pr("Verdict: PASS"), [_c("Re-verified.\nVerdict: FAIL")], "strikersam")
    assert not d.ok and "FAIL" in d.reason


def test_fail_then_pass_allows():
    comments = [_c("Verdict: FAIL"), _c(f"Fixed, re-verified.\nVerdict: PASS {HEAD}", "github-actions[bot]")]
    assert vv.decide(_pr(), comments, "strikersam").ok


def test_untrusted_commenter_cannot_clear_gate():
    d = vv.decide(_pr(), [_c(f"Verdict: PASS {HEAD}", "drive-by-user")], "strikersam")
    assert not d.ok


def test_dependabot_and_label_exempt():
    assert vv.decide(_pr(author="dependabot[bot]"), [], "strikersam").ok
    assert vv.decide(_pr(labels=("verifier-exempt",)), [], "strikersam").ok


def test_workflow_permissions_and_status_context():
    wf = yaml.safe_load((ROOT / ".github/workflows/verifier-verdict.yml").read_text())
    assert wf["permissions"] == {"contents": "read", "pull-requests": "read",
                                 "issues": "read", "statuses": "write"}
    script = (ROOT / ".github/scripts/verifier_verdict.py").read_text()
    assert '"context": "Verifier verdict"' in script


def test_empty_login_is_never_trusted():
    pr = {"body": "", "user": {}, "labels": [], "head": {"sha": HEAD}}
    assert not vv.decide(pr, [{"body": f"Verdict: PASS {HEAD}", "user": None}], "strikersam").ok


def test_the_agency_verifier_names_the_commit_in_the_form_the_gate_reads():
    from tasks.independent_verifier import verdict_comment

    comment = verdict_comment({"judge": {"verdict": "APPROVED"}, "verified_head": HEAD,
                               "steps": [{"executed_checks": ["pytest -x"]}]})
    assert vv.decide(_pr(), [_c(comment)], "strikersam").ok
    assert not vv.decide({**_pr(), "head": {"sha": OLD}}, [_c(comment)], "strikersam").ok


def test_api_failure_exits_nonzero(monkeypatch):
    import urllib.error

    def _boom(*a, **k):
        raise urllib.error.HTTPError("u", 403, "Forbidden", {}, None)

    monkeypatch.setenv("REPO", "o/r")
    monkeypatch.setenv("PR_NUMBER", "1")
    monkeypatch.setenv("GH_TOKEN", "t")
    monkeypatch.setattr(vv, "_get", _boom)
    assert vv.main() == 1
