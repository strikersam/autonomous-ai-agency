"""Optional attribution label on cost records — #2018 item 2.

Pins three things: a record carries its label, the summary can be filtered by
it, and with no label anywhere the summary is exactly what it was before.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

import pytest

import packages.ai.cost_tracker as ct

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def mod():
    """Load services/cost_attribution.py by path (see test_cost_attribution_grouping)."""
    spec = importlib.util.spec_from_file_location(
        "cost_attribution_label_under_test", REPO_ROOT / "services" / "cost_attribution.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv("COST_ATTRIBUTION_LABEL", raising=False)
    ct.clear_stats()
    yield
    ct.clear_stats()


def _record(label: str | None = None, model: str = "claude-sonnet-4-6", tag: str = "reasoning") -> None:
    ct.record_usage(model, provider_id="anthropic", prompt_tokens=1_000_000,
                    completion_tokens=0, tag=tag, label=label)


class TestCostTrackerLabel:
    def test_unset_label_leaves_the_snapshot_unchanged(self):
        _record()
        snap = ct.get_stats()
        assert set(snap) == {"models", "by_tag", "totals"}
        assert "by_label" not in json.dumps(snap)

    def test_unlabelled_output_is_byte_identical_to_label_free_call(self):
        _record()
        _record(model="claude-haiku-4-5-20251001", tag="code_generation")
        with_kw = json.dumps(ct.get_stats(), sort_keys=False)
        ct.clear_stats()
        ct.record_usage("claude-sonnet-4-6", provider_id="anthropic",
                        prompt_tokens=1_000_000, completion_tokens=0, tag="reasoning")
        ct.record_usage("claude-haiku-4-5-20251001", provider_id="anthropic",
                        prompt_tokens=1_000_000, completion_tokens=0, tag="code_generation")
        assert json.dumps(ct.get_stats(), sort_keys=False) == with_kw

    def test_record_carries_the_label_and_filter_narrows_the_summary(self):
        _record(label="acme")
        _record(label="globex", model="claude-haiku-4-5-20251001", tag="code_generation")
        _record()  # unlabelled

        acme = ct.get_stats(label="acme")
        assert acme["label"] == "acme"
        assert list(acme["models"]) == ["claude-sonnet-4-6"]
        assert list(acme["by_tag"]) == ["reasoning"]
        assert acme["totals"]["calls"] == 1

        full = ct.get_stats()
        assert full["totals"]["calls"] == 3
        assert set(full["by_label"]) == {"acme", "globex"}
        assert full["by_label"]["acme"]["estimated_cost_usd"] == acme["totals"]["estimated_cost_usd"]

    def test_unknown_label_returns_empty_aggregates(self):
        _record(label="acme")
        snap = ct.get_stats(label="nobody")
        assert snap["models"] == {} and snap["by_tag"] == {}
        assert snap["totals"] == {"calls": 0, "estimated_cost_usd": 0.0}

    def test_control_supplies_the_default_and_explicit_empty_opts_out(self, monkeypatch):
        monkeypatch.setenv("COST_ATTRIBUTION_LABEL", "team-a")
        _record()
        _record(label="")
        _record(label="team-b")
        full = ct.get_stats()
        assert full["by_label"]["team-a"]["calls"] == 1
        assert full["by_label"]["team-b"]["calls"] == 1
        assert full["totals"]["calls"] == 3

    def test_filtered_snapshot_groups_like_the_full_one(self, mod):
        _record(label="acme")
        _record(label="acme", model="claude-haiku-4-5-20251001", tag="code_generation")
        rows = mod.group_cost_snapshot(ct.get_stats(label="acme"), "model")
        assert sum(r["calls"] for r in rows) == 2


class TestCostAttributorLabel:
    def test_record_carries_label_and_report_filters(self, mod):
        attr = mod.CostAttributor()
        attr.record_usage(model="qwen3-coder:30b", prompt_tokens=500, completion_tokens=200, label="acme")
        attr.record_usage(model="gemma4:9b", prompt_tokens=100, completion_tokens=100)
        assert attr._records[0].label == "acme"
        assert attr._records[1].label is None

        report = attr.generate_report(label="acme").as_dict()
        assert report["total_calls"] == 1
        assert report["total_prompt_tokens"] == 500
        assert [m["model"] for m in report["per_model"]] == ["qwen3-coder:30b"]

        recent = attr.recent_usage()
        assert recent[0]["label"] == "acme"
        assert "label" not in recent[1]

    def test_unlabelled_report_and_recent_usage_unchanged(self, mod):
        attr = mod.CostAttributor()
        attr.record_batch([{"model": "qwen3-coder:30b", "prompt_tokens": 500, "completion_tokens": 200}])
        assert attr.generate_report().as_dict() == attr.generate_report(label=None).as_dict()
        assert set(attr.recent_usage()[0]) == {
            "model", "phase", "prompt_tokens", "completion_tokens", "latency_ms", "cost_usd",
        }

    def test_batch_passes_label_through(self, mod, monkeypatch):
        monkeypatch.setenv("COST_ATTRIBUTION_LABEL", "fallback")
        attr = mod.CostAttributor()
        attr.record_batch([{"model": "gemma4:9b", "label": "explicit"}, {"model": "gemma4:9b"}])
        assert [r.label for r in attr._records] == ["explicit", "fallback"]


class TestCostAttributionEndpoint:
    """The handler itself, called directly (auth is the route's Depends)."""

    @staticmethod
    def _call(**params):
        import asyncio

        from backend import server

        return asyncio.run(server.cost_attribution_stats(user={"email": "t@example.com"}, **params))

    def test_label_query_narrows_and_combines_with_group_by(self):
        _record(label="acme")
        _record(label="globex", model="claude-haiku-4-5-20251001", tag="code_generation")
        body = self._call(group_by="model", label="acme")
        assert body["label"] == "acme"
        assert [g["key"] for g in body["groups"]] == ["claude-sonnet-4-6"]

    def test_no_label_query_returns_the_unfiltered_snapshot(self):
        _record()
        assert self._call(group_by=None, label=None) == ct.get_stats()


class TestLabelNormalisation:
    """Filters normalise like recording does, and a label is bounded in length."""

    def test_get_stats_filter_strips_like_recording(self):
        _record(label="  pad  ")
        assert ct.get_stats(label="  pad  ")["totals"]["calls"] == 1

    def test_generate_report_filter_strips_like_recording(self, mod):
        attr = mod.CostAttributor()
        attr.record_usage(model="claude-sonnet-4-6", prompt_tokens=10, completion_tokens=0, label="z")
        assert attr.generate_report(label=" z ").total_calls == 1

    def test_a_long_label_is_capped(self):
        from packages.config.cost_settings import MAX_COST_LABEL_LEN
        _record(label="x" * 10_000)
        labels = list(ct.get_stats()["by_label"])
        assert labels == ["x" * MAX_COST_LABEL_LEN]
        assert ct.get_stats(label="x" * 10_000)["totals"]["calls"] == 1
