"""Open comments of review bots are judged and then resolved; a person's never are (tasks/review_threads.py)."""
from __future__ import annotations

import pytest

from tasks import independent_verifier as iv
from tasks import review_threads as rt
from tests.test_pr_upkeep import H, agency, switch  # noqa: F401 - fixtures

BEFORE, PASSED, AFTER = "2026-12-01T09:00:00Z", "2026-12-01T10:00:00Z", "2026-12-01T11:00:00Z"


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


@pytest.mark.parametrize("threads, judged, done", [
    ([_thread(BOT)], True, "resolved"),
    ([_thread(BOT)], False, "unjudged"),
    ([_thread(("Bot", AFTER, "new"))], True, "unjudged"),
    ([_thread(BOT, ("Bot", AFTER, "still open"))], True, "unjudged"),
    ([_thread(BOT, ("User", BEFORE, "please fix"))], True, None),
    ([_thread(BOT), _thread(("User", BEFORE, "why?"))], True, None),
    ([_thread((None, BEFORE, "deleted account"))], True, None),
    ([_thread(BOT, more=True)], True, None),
    ([_thread(BOT)] * 21, True, None),
    ([_thread(BOT, resolved=True)], True, None),
    ([], True, None),
])
async def test_only_judged_bot_comments_are_resolved(github, threads, judged, done):
    github["threads"] = threads
    assert await rt.settle("acme/shop", 7, "t", PASSED, judged) == done
    assert github["resolved"] == (["T1"] if done == "resolved" else [])


async def test_nothing_is_resolved_when_not_all_threads_can_be_read(github):
    github["more"] = True
    with pytest.raises(ValueError):
        await rt.settle("acme/shop", 7, "t", PASSED, True)
    assert github["resolved"] == [] and await rt.findings_to_judge("acme/shop", 7, "t") == []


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
    assert "- app.py: ** Major ** `n` can be None\n" in briefs[0] and "long" not in briefs[0]
    assert f"\n{iv.JUDGED_LINE} 1\n" in iv.verdict_comment(run)


def _blocked(agency, github, *, judged: bool):  # noqa: F811
    agency.gh.pr["mergeable_state"], agency.gh.token = "blocked", "t"
    if judged:
        agency.gh.comments[0]["body"] = agency.gh.comments[0]["body"].replace("Notes:", f"{iv.JUDGED_LINE} 1\nNotes:")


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
