"""tasks/service.py: what counts as spending the operator's money, and who said it."""

from __future__ import annotations

import time

import pytest

from tasks.models import Task, TaskComment
from tasks.service import _is_spending, by_a_person

AGENT = "agent_4a117aa435edac28"


def _task(author: str, body: str, **kw) -> Task:
    task = Task(owner_id="o@x.com", title="Fix the cart total", agent_id="dev", **kw)
    task.comments.append(TaskComment(author=author, body=body))
    return task


@pytest.mark.parametrize("body", [
    "Customers can pay with PayPal again.",
    "Fixed: customers and guests can buy a gift card.",
    "Users were able to subscribe to the paid plan in the test.",
    "The log line says paid providers: none.",
    "NOT USEFUL: the tool only works with its paid plan.",
    "Reviewed the code that renews domains and its tests.",
    "All 12 tests passed.",
])
@pytest.mark.parametrize("author", [AGENT, "specialist:6a3cea31d007e7483713fe6a", "agent:dev", "dev", "verifier"])
def test_a_report_about_the_product_is_no_purchase(author, body):
    assert not _is_spending(_task(author, body))


@pytest.mark.parametrize("body", [
    "Next: buy the pro plan.",
    "Done so far.\n- Buy more credits for the API",
    "**Recommendation:** upgrade to the business plan.",
    "We need to subscribe to the service first.",
    "The API requires a paid plan.",
    "A paid subscription is needed to go on.",
    "I will purchase the domain in the next run.",
    "Tell the user to buy the pro plan.",
    "Customers asked for it, so we should buy more credits.",
    "> USEFUL: a paid plan of the tool, for the scans",
    "**USEFUL**: purchases through the reseller",
    "Please top up the account with $20.",
    "Let's order two servers.",
])
@pytest.mark.parametrize("author", [AGENT, "agent:dev", "verifier"])
def test_an_agents_proposal_to_buy_is_a_purchase(author, body):
    assert _is_spending(_task(author, body))


@pytest.mark.parametrize("text", ["Customers can pay with PayPal again.", "paid plan"])
def test_what_a_person_writes_counts_in_full(text):
    assert _is_spending(_task("priya@x.com", text))
    assert _is_spending(Task(owner_id="o@x.com", title=text))


def test_who_is_a_person():
    task = Task(owner_id="o@x.com", title="x", agent_id="6a12d8523615e29a646002cc")
    assert by_a_person("6a12d8523615e29a646002cb", task) and by_a_person("priya@x.com", task)
    assert not any(by_a_person(a, task) for a in (AGENT, "specialist:6a3c", task.agent_id, "system", "", None))


@pytest.mark.parametrize("start,repeat,end", [
    ("", "customers can pay ", ""), ("", "* ", "buy"), ("customers ", "a ", "buy credits"), ("", "buy customers ", "")])
def test_a_long_report_takes_no_time(start, repeat, end):
    body = start + repeat * ((9_900 - len(start + end)) // len(repeat)) + end  # a comment holds 10,000 characters
    began = time.perf_counter()
    _is_spending(_task(AGENT, body))
    assert time.perf_counter() - began < 2
