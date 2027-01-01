"""Every completed model call reaches the dashboard's token and cost figures."""
from __future__ import annotations

import asyncio
import types
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from packages.ai import cost_tracker, usage_ledger
from packages.storage import state_persistence


@pytest.fixture
def db(tmp_path, monkeypatch):
    """A real SQLite store behind both the ledger and the endpoints."""
    import backend.server as server
    from packages.storage.sqlite import SQLiteStore

    store = SQLiteStore(str(tmp_path / "usage.db"))
    monkeypatch.setenv("STORAGE_BACKEND", "sqlite")
    monkeypatch.setattr(server, "get_db", lambda: store)
    monkeypatch.setattr(state_persistence, "persistence_enabled", lambda: True)
    usage_ledger._buffer.clear()
    state_persistence.reset()
    yield server
    usage_ledger._buffer.clear()
    cost_tracker.clear_stats()


ADMIN = {"_id": "1", "email": "a@b.test", "role": "admin"}


def _call(model="gpt-4o-mini", prompt=1000, completion=500, **kw):
    cost_tracker.record_usage(model, provider_id="openai", prompt_tokens=prompt,
                              completion_tokens=completion, **kw)


async def test_a_recorded_call_shows_in_every_usage_endpoint(db):
    with usage_ledger.identity(email="a@b.test", task_name="chat completion"):
        _call(tag="reasoning", latency_ms=120)
    summary = (await db.observability_metrics(user=ADMIN))["summary_24h"]
    assert summary["total_requests"] == 1 and summary["total_tokens"] == 1500
    assert summary["total_spend_usd"] > 0
    assert summary["by_tag"]["reasoning"]["calls"] == 1
    trace = (await db.observability_traces(limit=50, offset=0, user=ADMIN))["traces"][0]
    assert (trace["model"], trace["provider"], trace["latency_ms"]) == ("gpt-4o-mini", "openai", 120)
    assert trace["email"] == "a@b.test"
    week = await db.observability_savings(period="week", bucket="day", user=ADMIN)
    assert [b["requests"] for b in week["time_series"]] == [1]


async def test_a_call_from_yesterday_evening_is_inside_the_last_24_hours(db):
    row = usage_ledger.build_row("m", 5, 5)
    row["timestamp"] = datetime.now(timezone.utc) - timedelta(hours=23, minutes=50)
    await db.get_db().local_metrics.insert_one(row)
    assert (await db.observability_metrics(user=ADMIN))["summary_24h"]["total_requests"] == 1


async def test_a_call_made_in_a_worker_thread_is_kept_until_the_next_read(db):
    await asyncio.to_thread(_call)
    assert len(usage_ledger._buffer) == 1
    assert (await db.observability_metrics(user=ADMIN))["summary_24h"]["total_requests"] == 1


async def test_rows_survive_a_failed_write_without_duplicates(db, monkeypatch):
    real = state_persistence.collection
    monkeypatch.setattr(state_persistence, "collection", lambda name: None)
    _call()
    _call()
    await usage_ledger.flush()
    assert len(usage_ledger._buffer) == 2
    monkeypatch.setattr(state_persistence, "collection", real)
    assert (await db.observability_metrics(user=ADMIN))["summary_24h"]["total_requests"] == 2


async def test_the_gateway_path_does_not_store_a_second_row(db):
    _call(persist=False)
    assert (await db.observability_metrics(user=ADMIN))["summary_24h"]["total_requests"] == 0


async def test_a_proxied_call_is_stored_once_without_mongo_or_langfuse(db, monkeypatch):
    from langfuse_obs import emit_chat_observation

    monkeypatch.delenv("MONGO_URL", raising=False)
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    await asyncio.to_thread(
        emit_chat_observation, email="a@b.test", department="d", key_id=None, model="m1",
        messages=[], output_text="", prompt_tokens=8, completion_tokens=2)
    summary = (await db.observability_metrics(user=ADMIN))["summary_24h"]
    assert (summary["total_requests"], summary["total_tokens"]) == (1, 10)


async def test_an_abandoned_stream_is_stored(db):
    from packages.gateway import context

    token = context._call_var.set(context.GatewayCall(consumer="c", request_id="r"))
    with pytest.raises(asyncio.CancelledError), context.record_if_abandoned("m1", lambda: (9, 1, False)):
        raise asyncio.CancelledError
    context._call_var.reset(token)
    assert (await db.observability_metrics(user=ADMIN))["summary_24h"]["total_tokens"] == 10


async def test_the_newest_rows_survive_paging(db, monkeypatch):
    monkeypatch.setattr(usage_ledger, "_PAGE", 2)
    for n in range(5):
        _call(prompt=n + 1, completion=0)
        await usage_ledger.flush()
    assert (await db.observability_metrics(user=ADMIN))["summary_24h"]["total_tokens"] == 15
    page = (await db.observability_traces(limit=2, offset=0, user=ADMIN))["traces"]
    assert [t["prompt_tokens"] for t in page] == [5, 4]


async def test_a_member_sees_only_their_own_calls(db, monkeypatch):
    _call()
    with usage_ledger.identity(email="me@b.test"):
        _call(prompt=1, completion=1)
    me = {"_id": "2", "email": "me@b.test", "role": "user"}
    metrics = await db.observability_metrics(user=me)
    assert metrics["summary_24h"]["total_tokens"] == 2 and len(metrics["recent_traces"]) == 1
    assert len((await db.observability_traces(limit=50, offset=0, user=me))["traces"]) == 1
    usage = await db.observability_usage(period="week", user=me)
    assert (usage["total_requests"], usage["requests_24h"]) == (1, 1)
    monkeypatch.setattr(db, "_period_cutoff", lambda p: datetime.now(timezone.utc))
    assert (await db.observability_usage(period="week", user=me))["requests_24h"] == 0


async def test_a_bad_row_does_not_block_and_a_cancelled_write_is_not_lost(db, monkeypatch):
    stored: dict[str, dict] = {}

    class Col:
        async def insert_one(self, row):
            if row["model"] == "bad":
                raise ValueError("no")
            if row["model"] == "slow" and row["_id"] not in stored:
                stored[row["_id"]] = row
                raise asyncio.CancelledError
            stored[row["_id"]] = row

        async def create_index(self, *a, **k):
            return None

    monkeypatch.setattr(usage_ledger, "_collection", lambda: Col())
    for model in ("bad", "slow", "good"):
        usage_ledger.store(usage_ledger.build_row(model, 1, 1))
    await usage_ledger.flush()
    with pytest.raises(asyncio.CancelledError):
        await usage_ledger.flush()
    await usage_ledger.flush()
    await usage_ledger.flush()
    assert sorted(r["model"] for r in stored.values()) == ["good", "slow"]
    assert [r["model"] for r in usage_ledger._buffer] == ["bad"]


async def test_the_failover_client_records_usage(db, monkeypatch):
    from packages.ai import failover_client as fc

    reply = httpx.Response(200, json={
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 70, "completion_tokens": 7},
    }, request=httpx.Request("POST", "https://x.test"))

    async def post(self, *a, **k):
        return reply

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    provider = types.SimpleNamespace(
        id="nvidia", base_url="https://x.test/v1", api_key="k", key_env="", models=["m1"],
        default_model="m1", preferred=False, free_only=False, pinned_model=True)
    manager = types.SimpleNamespace(resolve_model=lambda p, m: "m1",
                                    record_success=lambda *a, **k: None)
    monkeypatch.setattr("packages.ai.inference_policy.permits", lambda *a: True)
    with usage_ledger.tally() as spent:
        result, _ = await fc._try_provider(provider, {"model": "m1", "messages": []}, manager, [],
                                           30.0, fc._Budget(3, 30.0))
    assert result is not None and (spent.calls, spent.tokens) == (1, 77)
    assert (await db.observability_metrics(user=ADMIN))["summary_24h"]["total_tokens"] == 77


async def test_tally_counts_child_tasks_and_not_calls_outside():
    async def child():
        _call(prompt=10, completion=1)

    with usage_ledger.tally() as spent:
        await asyncio.gather(child(), asyncio.create_task(child()))
    _call()
    assert (spent.calls, spent.tokens) == (2, 22)


def test_native_anthropic_replies_report_real_tokens():
    reply = types.SimpleNamespace(usage=types.SimpleNamespace(input_tokens=30, output_tokens=5))
    assert cost_tracker.record_anthropic_usage("claude-x", "anthropic", reply) == (30, 5)
    body = {"usage": {"input_tokens": 30, "output_tokens": 5, "cache_read_input_tokens": 100}}
    assert cost_tracker.record_anthropic_usage("claude-x", "anthropic", body) == (130, 5)


async def test_run_usage_adds_up_over_attempts():
    from packages.runs.task_binding import add_usage

    class Store:
        run = types.SimpleNamespace(run_id="r", usage={"provider_waits": 1})

        async def get(self, _id):
            return self.run

        async def update(self, _id, fields, *, token=None):
            self.run.usage = fields["usage"]
            return True

    binding = types.SimpleNamespace(store=Store(), run_id="r", recording=True, fenced=False, token=3)
    await add_usage(binding, 100, 0.25)
    await add_usage(binding, 50, 0.25)
    assert Store.run.usage == {"provider_waits": 1, "tokens": 150, "cost_usd": 0.5}
