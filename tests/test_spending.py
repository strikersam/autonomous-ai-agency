"""tasks/service.py: what counts as spending the operator's money, and who said it."""

from __future__ import annotations

import time

import pytest

from tasks.models import Task, TaskComment
from tasks.review_autopilot import DECLINED
from tasks.service import _is_spending, by_a_person, why_a_person_is_asked

AGENT = "agent_4a117aa435edac28"


def _task(author: str, body: str, **kw) -> Task:
    task = Task(owner_id="o@x.com", title="Fix the cart total", agent_id="dev", **kw)
    task.comments.append(TaskComment(author=author, body=body))
    return task


@pytest.mark.parametrize("body", [
    "Customers can pay with PayPal again.",
    "Visitors who can now pay by card see a receipt.",
    "Fixed: customers and guests can buy a gift card.",
    "Users were able to subscribe to the paid plan in the test.",
    "Changed `services/paid_plan.py` and its test.",
    "- Tested that the page shows the paid plan.",
    "NOT USEFUL: the tool only works with its paid plan.",
    "All 12 tests passed.",
    "Changed `scripts/add-credits.py` and its test.",
    "Fixed the typo in tools/subscribe.js.",
    "Modified `scripts/add-credits.py`.",
    "Files changed: scripts/add-credits.py, docs/buy.md",
    "Updated src/buy.js and src/pay.js.",
    "Customers can buy a plan on the agency page.",
    "Reviewed docs/buy.md and found no defects.",
    "Customers can pay the agency by card again.",
    "Changed scripts/add-credits.py to use the new API.",
    "Changed scripts/add-credits.py and tools/subscribe.js.",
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
    "To unblock users, buy more credits for the API.",
    "The best way forward is to buy the pro plan.",
    "Now subscribe to the Pro plan at $29/mo.",
    "Action item - buy the pro plan",
    "Owner action \u2014 purchase the domain",
    "To reach more customers, purchase ads on Google for $50.",
    "To keep clients happy: buy the pro plan",
    "Users hit the rate limit, upgrade to the pro plan",
    "For more subscribers, launch an ad campaign",
    "Our users must pay $5, so buy a Stripe plan for us",
    "Customers can transfer money, buy credits for $5",
    "I bought nothing yet, buy the pro plan to continue",
    "USEFUL - buy the pro plan",
    "I am purchasing the domain example.com now",
    "Trying to buy the domain",
    "Proceeding to purchase the plugin licence",
    "About to pay the invoice of $300",
    "## Next steps\n- Paid plan of Foo for $20",
    "Recommended:\n- paid plan of Foo ($20)",
    "Get the paid plan",
    "Use paid models for this task",
    "It is worth paying $49 a month for the tool",
    "Verified that the only way forward is to buy the pro plan.",
    "Checked that we have to subscribe to the paid plan.",
    "Verified that buying the pro plan solves the rate limit.",
    "Read the docs which recommend buying the pro plan.",
    "Updated the plan to buy the domain tomorrow.",
    "Ran out of free quota which means buying more credits.",
    "Fixed everything except that somebody has to buy the licence.",
    "Tested that the page shows the paid plan we should take.",
    "Tested that the page shows the paid plan, get it.",
    "Set `allow_paid_brain` to true.",
    "Switch the brain policy to `explicit_paid`.",
    "Spend `$200` on Google Ads.",
    "Send `$300` to the vendor.",
    "Order `ads` for `$50`.",
    "Hire a `freelancer`.",
    "NOT USEFUL: the free version is too small so get the paid plan.",
    "NOT USEFUL: only the paid plan works, take the paid plan.",
    "Run `python scripts/add-credits.py --amount 200`.",
    "Run the script scripts/add-credits.py now.",
    "Invoke tools/subscribe.js",
    "Next: scripts/add-credits.py",
    "Changed the config, now trigger the job in scripts/add-credits.py.",
    "Updated scripts/add-credits.py and execute it.",
    "Updated scripts/add-credits.py and ran it.",
    "I ran the job in scripts/add-credits.py.",
    "Read the docs and then `scripts/add-credits.py --amount 200`.",
    "Updated the plan: scripts/add-credits.py --amount 200",
    "Changed docs/plan.md to use the script scripts/add-credits.py.",
    "Changed scripts/add-credits.py to use the new API, then run it.",
    "Customers can pay the agency, and the agency tops up.",
    "Customers can pay the agency, so upgrade to the pro plan.",
    "Added a step: `scripts/add-credits.py` --amount 200",
    "Now run\nscripts/add-credits.py, see the docs",
    "Kick off the job in scripts/add-credits.py.",
    "We should buy decode speed, it costs 20 a month.",
    "Order the hosting from docs/hosting.md for $50.",
    "Spend the budget in docs/ads.md: $200 on Google Ads.",
    "Send the vendor in docs/vendors.md $300.",
    "Updated docs/ads.md, now transfer the amount in docs/invoice.md, $120, today.",
    "Sign up via docs/vendors/stripe/readme.md for the pro plan.",
    "Increase docs/finance/2027/ads.md budget.",
    "Customers can buy a seat from the agency if the agency buys a plan.",
    "Customers can pay, and the agency tops up.",
    "Call tools/subscribe.js to get the plan.",
    "For more visitors now buy ads.",
    "Our clients can buy the licence for us.",
    "To serve new users will buy a server.",
    "Customers can pay buy the pro plan.",
    "Customers can buy the paid plan provider we need.",
    "Fixed the limit, buy the pro plan now",
    "Reviewed the options and buy the pro plan",
    "Customers can subscribe, buy the paid plan for us",
    "Customers can pay and buy the pro plan for us",
    "NOT USEFUL: too small. Buy the bigger tool.",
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


@pytest.mark.parametrize("author,body,fields,declined,reason", [
    ("dev", "Done.", {"tags": ["spend"]}, True, "may spend money"),
    ("o@x.com", "Buy the pro plan.", {}, False, "may spend money"),
    (AGENT, "Next: buy the pro plan.", {}, False, "report mentions spending"),
    ("verifier", "The goal is unclear.", {}, True, "reviewer did not approve this, so"),
    (AGENT, "Next: buy the pro plan.", {}, True, "did not approve this and a comment mentions spending"),
    ("dev", "Done.", {"tags": ["risk:secrets"]}, False, "too risky to start"),
    ("dev", "Done.", {}, False, "set to ask you"),
])
def test_the_reason_for_asking_is_true_and_in_plain_words(author, body, fields, declined, reason):
    task = _task(author, body, **fields)
    if declined:
        task.add_log("left for a person", event_type=DECLINED)
    text = why_a_person_is_asked(task)
    assert reason in text and "requires_approval" not in text


def test_an_old_decline_is_not_the_reason_after_an_approval():
    task = _task(AGENT, "Next: buy the pro plan.")
    task.add_log("left for a person", event_type=DECLINED)
    task.add_log("approved", event_type="approval_decision")
    assert "report mentions spending" in why_a_person_is_asked(task)
