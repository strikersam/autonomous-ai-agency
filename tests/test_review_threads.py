"""Open comments of review bots are judged and then resolved; a person's never are (tasks/review_threads.py)."""
from __future__ import annotations

import pytest

from tasks import independent_verifier as iv
from tasks import review_threads as rt
from tests.test_pr_upkeep import H, agency, switch  # noqa: F401 - fixtures

BEFORE, AFTER = "2026-12-01T09:00:00Z", "2026-12-01T11:00:00Z"


def _thread(*comments, resolved=False, more=False):
    return {"id": "T1", "isResolved": resolved, "path": "app.py", "comments": {
        "pageInfo": {"hasNextPage": more},
        "nodes": [{"body": body, "createdAt": at, "author": who and {"__typename": who, "login": "x"}}
                  for who, at, body in comments]}}


BOT = ("Bot", BEFORE, "<!-- x -->**<b>Major</b>** `n` can be None\n<details>long</details>")


@pytest.fixture
def github(monkeypatch):
    state = {"threads": [_thread(BOT)], "resolved": [], "more": False}

    async def graphql(_token, query, variables):
        if query == rt._RESOLVE:
            state["resolved"].append(variables["id"])
            return {"resolveReviewThread": {}}
        return {"repository": {"pullRequest": {"reviewThreads": {
            "pageInfo": {"hasNextPage": state["more"]}, "nodes": state["threads"]}}}}
    monkeypatch.setattr(rt, "_graphql", graphql)
    return state


@pytest.mark.parametrize("threads, seen, done", [
    ([_thread(BOT)], [_thread(BOT)], "resolved"),
    ([_thread(BOT)], [], "unjudged"),
    ([_thread(BOT), _thread(("Bot", BEFORE, "came while the model was judging"))], [_thread(BOT)], "unjudged"),
    ([_thread(BOT, ("Bot", AFTER, "still open"))], [_thread(BOT)], "unjudged"),
    ([_thread(("Bot", BEFORE, "edited"))], [_thread(BOT)], "unjudged"),
    ([_thread(BOT, ("User", BEFORE, "please fix"))], None, None),
    ([_thread(BOT), _thread(("User", BEFORE, "why?"))], None, None),
    ([_thread((None, BEFORE, "deleted account"))], None, None),
    ([_thread(BOT, more=True)], None, None),
    ([_thread(BOT)] * 21, None, None),
    ([_thread(BOT, ("Bot", BEFORE, "x" * 6000))], None, None),
    ([_thread(("Bot", BEFORE, "<!-- x -->"))], None, None),
    ([_thread(BOT, resolved=True)], None, None),
    ([], None, None),
])
async def test_only_threads_the_verifier_saw_are_resolved(github, threads, seen, done):
    github["threads"] = threads
    judged = {rt.fingerprint(t) for t in (threads if seen is None else seen)}
    assert await rt.settle("acme/shop", 7, "t", judged) == done
    assert github["resolved"] == (["T1"] if done == "resolved" else [])


@pytest.mark.parametrize("body, text", [
    ("<details><summary>Major</summary>SQL injection here</details>", "app.py: Major SQL injection here"),
    ("a <details>b</details> c", "app.py: a b c"),
    ("Use List<str> not x < y: drops tables > always", "app.py: Use List<str> not x < y: drops tables > always"),
    ("if a<b && c>d then leak", "app.py: if a<b && c>d then leak"),
    ('<img src="x" width="1"/>a<br/>b', "app.py: a b"),
    ("<!-- only this -->", ""),
    ("x" * 6001, ""),  # the verifier would see only part of it
])
def test_a_finding_keeps_its_text(body, text):
    assert rt.finding(_thread(("Bot", BEFORE, body))) == text


async def test_a_finding_without_text_is_never_counted_as_judged(github):
    github["threads"] = [_thread(("Bot", BEFORE, "<!-- x -->"))]
    assert await rt.findings_to_judge("acme/shop", 7, "t") == {}


async def test_nothing_is_resolved_when_not_all_threads_can_be_read(github):
    github["more"] = True
    with pytest.raises(ValueError):
        await rt.settle("acme/shop", 7, "t", {"x"})
    assert github["resolved"] == [] and await rt.findings_to_judge("acme/shop", 7, "t") == {}


async def test_the_verifier_gets_the_findings_as_plain_text(github, monkeypatch):
    briefs = []

    async def judge(brief):
        briefs.append(brief)
        return {"verdict": "APPROVED", "notes": "n is never None"}

    async def exercise(_pr):
        return {"files": ["app.py"], "diff": "+x", "head_sha": H, "checks": None}

    async def post(_pr, _run, _task):
        return None
    monkeypatch.setattr(iv, "_judge", judge)
    monkeypatch.setattr(iv, "_exercise", exercise)
    monkeypatch.setattr(iv, "_post_verdict", post)
    monkeypatch.setattr(iv, "_token_for", lambda _url: "t")

    class Run:
        output, metadata, artifacts, runtime_id = "PR: https://github.com/acme/shop/pull/7", {}, [], "internal_agent"
    run = await iv._verify(object(), Run())
    assert "- app.py: ** Major ** `n` can be None long\n" in briefs[0]
    assert f"\n{iv.JUDGED_LINE} {rt.fingerprint(_thread(BOT))}\n" in iv.verdict_comment(run)


def _blocked(agency, github, *, judged: bool):  # noqa: F811
    agency.gh.pr["mergeable_state"], agency.gh.token = "blocked", "t"
    if judged:
        agency.gh.comments[0]["body"] = agency.gh.comments[0]["body"].replace("Notes:", f"{iv.JUDGED_LINE} {rt.fingerprint(_thread(BOT))}\nNotes:")


async def test_a_verified_pull_request_is_freed(agency, github):  # noqa: F811
    _blocked(agency, github, judged=True)
    assert "resolved" in await agency() and github["resolved"] == ["T1"]


async def test_comments_nobody_judged_are_judged_first(agency, github, monkeypatch):  # noqa: F811
    asked = []

    async def verify(task, _result):
        asked.append(task.task_id)
        return None
    monkeypatch.setattr("tasks.independent_verifier.verify", verify)
    _blocked(agency, github, judged=False)
    await agency()
    assert len(asked) == 1 and github["resolved"] == []


async def test_nothing_is_resolved_with_autonomy_off(agency, github, switch):  # noqa: F811
    _blocked(agency, github, judged=True)
    switch(False)
    assert await agency() is None and github["resolved"] == []


@pytest.mark.timeout(5)
def test_an_unclosed_tag_does_not_stall_the_server():
    assert rt.finding(_thread(("Bot", BEFORE, "<a x=" + " " * 65000 + "end"))) == "app.py: <a x= end"
