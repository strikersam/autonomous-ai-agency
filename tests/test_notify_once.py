"""send_once: a step's notification is sent at most once, even when the step is replayed (B3)."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from packages.runs import notify_once
from packages.runs import worker as worker_mod
from packages.runs.lease import RunLease, run_lease_key
from packages.runs.models import RunRecord
from packages.runs.operations import OperationLedger
from packages.runs.store import RunStore
from tests._runs_backends import open_pair


class Clock:
    def __init__(self) -> None:
        self.now = 2_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
async def held(tmp_path: Path):
    """A run whose lease this context holds, the way a worker's composition pass does."""
    async with open_pair("sqlite", tmp_path) as (a, _):
        store = RunStore(a)
        run = await store.create(RunRecord())
        clock = Clock()
        lease = RunLease(a)
        token = await lease.acquire(run_lease_key(run.run_id), "w1", 300.0, run.run_id,
                                    now=clock.now)
        await store.update(run.run_id, {"lease_token": token, "lease_owner": "w1"})
        bound = worker_mod._CURRENT.set(worker_mod.HeldLease(
            run_id=run.run_id, token=token, lease=lease, holder="w1", clock=clock))
        try:
            yield store, run.run_id
        finally:
            worker_mod._CURRENT.reset(bound)


class Sender:
    def __init__(self, outcome: notify_once.SendOutcome = "sent") -> None:
        self.calls, self.outcome = 0, outcome

    async def __call__(self) -> notify_once.SendOutcome:
        self.calls += 1
        return self.outcome


async def _step(store, key: str, *messages: str, sender: Sender) -> list[str]:
    """One step execution (a fresh scope, as the composer gives each execution)."""
    scope = notify_once.enter_step(key, store)
    try:
        return [await notify_once.send_once("telegram", "chat-1", m, sender) for m in messages]
    finally:
        notify_once.leave_step(scope)


async def test_outside_a_run_every_call_sends():
    sender = Sender()
    for _ in range(3):
        assert await notify_once.send_once("telegram", "chat-1", "hi", sender) == "sent"
    assert sender.calls == 3


async def test_a_replayed_step_does_not_send_its_message_again(held):
    store, run_id = held
    sender = Sender()
    await _step(store, "notify", "build failed", sender=sender)
    await _step(store, "notify", "build failed", sender=sender)  # recovery replays the step
    assert sender.calls == 1
    [op] = await OperationLedger(store).list(run_id)
    assert op.tool == "notify_telegram" and op.state.value == "committed"
    assert "build failed" not in str(op.model_dump())  # only a digest is stored


async def test_a_different_text_is_sent(held):
    store, _ = held
    sender = Sender()
    await _step(store, "notify", "first", sender=sender)
    await _step(store, "notify", "second", sender=sender)
    assert sender.calls == 2


async def test_two_identical_messages_sent_on_purpose_are_both_sent_once(held):
    store, run_id = held
    sender = Sender()
    await _step(store, "notify", "ping", "ping", sender=sender)  # occurrences #0 and #1
    await _step(store, "notify", "ping", "ping", sender=sender)  # the replay sends neither
    assert sender.calls == 2
    assert len(await OperationLedger(store).list(run_id)) == 2


async def test_a_refused_send_may_be_sent_again(held):
    store, run_id = held
    refused = Sender("not_sent")
    await _step(store, "notify", "x", sender=refused)
    [op] = await OperationLedger(store).list(run_id)
    assert op.state.value == "failed"
    ok = Sender()
    await _step(store, "notify", "x", sender=ok)
    assert ok.calls == 1


async def test_an_unknown_send_is_left_for_reconciliation(held):
    store, run_id = held
    await _step(store, "notify", "x", sender=Sender("unknown"))
    [op] = await OperationLedger(store).list(run_id)
    assert op.state.value == "executing"  # recovery parks the run instead of resending
    result = await OperationLedger(store).reconcile_run(run_id, now=op.op_deadline + 1)
    assert result.must_park and result.recheck_at is None


async def test_the_composer_gives_each_step_execution_its_own_count(held):
    """Through the real composer: the step scope is set for the executor's task."""
    from packages.runs.composer import Composer
    from packages.runs.composition import ChildJob, ChildOutcome, CompositionSpec, Step

    store, _ = held
    sender = Sender()

    async def execute(job: ChildJob) -> ChildOutcome:
        await notify_once.send_once("telegram", "chat-1", "same", sender)
        await notify_once.send_once("telegram", "chat-1", "same", sender)
        return ChildOutcome(success=True)

    spec = CompositionSpec(steps=[Step(key="a", title="a"), Step(key="b", title="b")])
    composer = Composer(store, execute, cancel_poll_s=0.01)
    root = await composer.start(spec)
    await asyncio.wait_for(composer.run(root.run_id, spec), 10)
    assert sender.calls == 4  # a#0, a#1, b#0, b#1: distinct messages, each sent once


class _FakeClient:
    """Stands in for httpx.AsyncClient: records posts, answers 200 with a message id."""

    posts: list[dict] = []

    def __init__(self, timeout: float) -> None:
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def post(self, url: str, json: dict):
        import httpx

        _FakeClient.posts.append(json)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}},
                              request=httpx.Request("POST", "https://api.telegram.org/x"))


@pytest.fixture
def fake_telegram(monkeypatch):
    from packages.runs import notify_telegram

    _FakeClient.posts = []
    monkeypatch.setattr(notify_telegram, "_client_factory", _FakeClient)
    return _FakeClient.posts


async def test_bot_sends_in_a_replayed_step_are_not_repeated(held, fake_telegram):
    """B4: telegram_bot's send helpers go through the ledger inside a run step."""
    import telegram_bot

    store, _ = held
    for _ in range(2):  # the step, then its replay after recovery
        scope = notify_once.enter_step("notify", store)
        try:
            await telegram_bot._send_keyboard("tok", 42, "approve?", [[{"text": "y"}]])
            await telegram_bot._send_message_with_id("tok", 42, "done")
        finally:
            notify_once.leave_step(scope)
    assert [p["text"] for p in fake_telegram] == ["approve?", "done"]


async def test_pr_card_inside_a_run_is_sent_once(held, fake_telegram, monkeypatch):
    from services import pr_approval_gate

    store, _ = held
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setattr(pr_approval_gate, "_telegram_chat_id", lambda: "42")
    pr = {"number": 5, "title": "t", "html_url": "https://github.com/o/r/pull/5",
          "user": {"login": "u"}, "head": {"ref": "b"}}
    results = []
    for _ in range(2):
        scope = notify_once.enter_step("card", store)
        try:
            results.append(await pr_approval_gate._real_send_card(pr))
        finally:
            notify_once.leave_step(scope)
    assert len(fake_telegram) == 1 and results[0] is True


@pytest.fixture
async def short_lease(tmp_path: Path):
    """A held run lease with only *ttl* seconds left (RUNS_LEASE_TTL_SEC set low)."""
    async with open_pair("sqlite", tmp_path) as (a, _):
        store = RunStore(a)

        async def hold(ttl: float):
            """Binds the lease in the test's own context (gone when the test ends)."""
            run = await store.create(RunRecord())
            clock = Clock()
            lease = RunLease(a)
            token = await lease.acquire(run_lease_key(run.run_id), "w1", ttl, run.run_id,
                                        now=clock.now)
            await store.update(run.run_id, {"lease_token": token, "lease_owner": "w1"})
            worker_mod._CURRENT.set(worker_mod.HeldLease(
                run_id=run.run_id, token=token, lease=lease, holder="w1", clock=clock))
            hold.clock, hold.lease = clock, lease
            return run.run_id

        yield store, hold


@pytest.mark.parametrize("ttl", [10.0, 20.0, 45.0])
async def test_a_short_run_lease_still_sends_once(short_lease, fake_telegram, ttl):
    """Verifier FAIL on 4e623d02: a lease shorter than SEND_TIMEOUT_S dropped the send."""
    import telegram_bot

    store, hold = short_lease
    run_id = await hold(ttl)
    for _ in range(2):
        scope = notify_once.enter_step("notify", store)
        try:
            assert await telegram_bot._send_message_with_id("tok", 42, "done") == 7
            await telegram_bot._send_keyboard("tok", 42, "approve?", [[{"text": "y"}]])
        finally:
            notify_once.leave_step(scope)
    assert [p["text"] for p in fake_telegram] == ["done", "approve?"]
    ops = await OperationLedger(store).list(run_id)
    assert [op.state.value for op in ops] == ["committed", "committed"]


async def _take_over(store, hold, run_id: str) -> None:
    """w1's lease expires and w2 takes the run over (w1 has not noticed yet)."""
    hold.clock.now += 60
    token = await hold.lease.acquire(run_lease_key(run_id), "w2", 30.0, run_id,
                                     now=hold.clock.now)
    assert token is not None
    await store.update(run_id, {"lease_token": token, "lease_owner": "w2"})


async def test_a_worker_that_lost_the_lease_sends_nothing(short_lease, fake_telegram):
    """Verifier FAIL on de0ac5f6: a stale holder sent without the once-only guard."""
    import telegram_bot
    from packages.runs.store import FencedOut

    store, hold = short_lease
    run_id = await hold(20.0)
    await _take_over(store, hold, run_id)
    scope = notify_once.enter_step("notify", store)
    try:
        assert await telegram_bot._send_message_with_id("tok", 42, "stale") is None
        with pytest.raises(FencedOut):
            await telegram_bot._send_keyboard("tok", 42, "stale", [[{"text": "y"}]])
    finally:
        notify_once.leave_step(scope)
    assert fake_telegram == [] and await OperationLedger(store).list(run_id) == []


async def test_a_replayed_delivery_reports_success(held, fake_telegram, monkeypatch):
    """Verifier note 2: the replay returned None/False, so the PR gate would resend."""
    import telegram_bot
    from services import pr_approval_gate

    store, _ = held
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setattr(pr_approval_gate, "_telegram_chat_id", lambda: "42")
    pr = {"number": 5, "title": "t", "html_url": "https://github.com/o/r/pull/5",
          "user": {"login": "u"}, "head": {"ref": "b"}}
    ids, cards = [], []
    for _ in range(2):
        scope = notify_once.enter_step("s", store)
        try:
            ids.append(await telegram_bot._send_message_with_id("tok", 42, "hi"))
            cards.append(await pr_approval_gate._real_send_card(pr))
        finally:
            notify_once.leave_step(scope)
    assert ids == [7, 7] and cards == [True, True] and len(fake_telegram) == 2


async def test_an_unknown_send_is_not_repeated_by_a_retry_of_the_step(held):
    """Verifier note 1: a retry without a crash re-sent a message whose outcome was unknown."""
    store, run_id = held
    sender = Sender("unknown")
    outcomes = []
    for _ in range(2):
        scope = notify_once.enter_step("s", store)
        try:
            outcomes.append(await notify_once.send_once("telegram", "42", "hi", sender))
        finally:
            notify_once.leave_step(scope)
    assert sender.calls == 1 and outcomes == ["unknown", "unknown"]
    [op] = await OperationLedger(store).list(run_id)
    assert op.state.value == "executing"
