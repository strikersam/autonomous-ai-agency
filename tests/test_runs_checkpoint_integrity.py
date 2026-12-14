"""tests/test_runs_checkpoint_integrity.py — the checkpoint mirror detects corruption and falls back.

Schema 2 envelopes carry a digest; a corrupt latest is skipped (the previous good one is
used, never a fresh start), schema 1 documents still read, and ``health`` reports it.
"""
from __future__ import annotations

import pytest

from packages.runs import checkpoints
from packages.runs.store import RunStore, set_run_store


@pytest.fixture(autouse=True)
def _store():
    set_run_store(RunStore())
    checkpoints.reset()
    yield
    checkpoints.reset()
    set_run_store(None)


def _cp(n: int) -> dict:
    return {"session_id": "s1", "step": n, "goal": "fix checkout"}


@pytest.mark.asyncio
async def test_saved_checkpoints_round_trip_newest_first():
    assert await checkpoints.save(_cp(1))
    assert await checkpoints.save(_cp(2))
    got = await checkpoints.load_latest("s1")
    assert [c["step"] for c in got] == [2, 1]
    assert (await checkpoints.health("s1"))["latest"] == "ok"


@pytest.mark.asyncio
async def test_corrupt_latest_falls_back_to_previous():
    await checkpoints.save(_cp(1))
    await checkpoints.save(_cp(2))
    table = checkpoints._checkpoints()
    doc = await table.get("s1")
    doc["latest"]["body"]["step"] = 99  # torn write: body no longer matches its digest
    await table.compare_and_set("s1", {}, {"latest": doc["latest"]})

    got = await checkpoints.load_latest("s1")
    assert [c["step"] for c in got] == [1]
    h = await checkpoints.health("s1")
    assert h["latest"] == "corrupt" and h["usable"] and h["fell_back"]


@pytest.mark.asyncio
async def test_saving_over_a_corrupt_latest_keeps_the_last_good_one():
    await checkpoints.save(_cp(1))
    table = checkpoints._checkpoints()
    await table.compare_and_set("s1", {}, {"latest": {"schema": 2, "sha256": "x", "body": {}}})
    await checkpoints.save(_cp(3))
    assert [c["step"] for c in await checkpoints.load_latest("s1")] == [3]
    doc = await table.get("s1")
    assert checkpoints.unseal(doc["latest"])[1] == "ok"


@pytest.mark.asyncio
async def test_both_corrupt_yields_nothing_rather_than_a_fresh_start():
    await checkpoints.save(_cp(1))
    table = checkpoints._checkpoints()
    await table.compare_and_set("s1", {}, {"latest": "garbage", "previous": {"schema": 7}})
    assert await checkpoints.load_latest("s1") == []
    assert (await checkpoints.health("s1"))["usable"] is False


@pytest.mark.asyncio
async def test_schema_one_documents_are_migrated_on_read_and_rewritten_on_save():
    table = checkpoints._checkpoints()
    await table.insert_if_absent("s1", {"session_id": "s1", "latest": _cp(1), "previous": None})
    assert [c["step"] for c in await checkpoints.load_latest("s1")] == [1]
    assert (await checkpoints.health("s1"))["latest"] == "legacy"
    await checkpoints.save(_cp(2))
    doc = await table.get("s1")
    assert checkpoints.unseal(doc["previous"]) == (_cp(1), "ok")


@pytest.mark.asyncio
async def test_workflow_checkpoints_can_be_keyed_by_run_id():
    assert await checkpoints.save({"plan": ["a"]}, session_id="run_1", run_id="run_1")
    assert await checkpoints.load_latest("run_1") == [{"plan": ["a"]}]


@pytest.mark.asyncio
async def test_saving_over_a_corrupt_latest_keeps_an_existing_previous():
    await checkpoints.save(_cp(1))
    await checkpoints.save(_cp(2))  # previous = 1
    table = checkpoints._checkpoints()
    await table.compare_and_set("s1", {}, {"latest": {"schema": 2, "sha256": "x", "body": {}}})
    await checkpoints.save(_cp(3))
    assert [c["step"] for c in await checkpoints.load_latest("s1")] == [3, 1]


def test_a_body_with_integer_keys_survives_a_json_round_trip():
    """SQLite stores JSON: integer keys come back as strings and must still verify."""
    import json

    sealed = checkpoints.seal({"tool_results": {2: "b", 10: "a"}})
    reread = json.loads(json.dumps(sealed))
    body, status = checkpoints.unseal(reread)
    assert status == "ok" and body["tool_results"] == {"2": "b", "10": "a"}
