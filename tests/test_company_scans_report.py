"""Scheduled company scans report what they find; only the SEO schedule changes code."""
from __future__ import annotations

import re

import pytest

from models.company_graph import Company
from services.company_agency import COMPANY_SCHEDULES, schedule_instruction

_SCANS = [s for s in COMPANY_SCHEDULES if s["name_suffix"] != "seo-geo-aeo-aio-audit"]


def _text(schedule: dict) -> str:
    return schedule_instruction(Company(name="Acme", domain="acme.test"), schedule)


@pytest.mark.parametrize("schedule", _SCANS, ids=lambda s: s["name_suffix"])
def test_a_scan_says_that_it_only_reports(schedule):
    text = _text(schedule)
    assert "change no files" in text and "open no pull request" in text


def test_the_seo_schedule_may_still_fix_what_it_finds():
    seo = next(s for s in COMPANY_SCHEDULES if s["name_suffix"] == "seo-geo-aeo-aio-audit")
    assert "the platform opens one pull request" in _text(seo) and "change no files" not in _text(seo)


@pytest.mark.parametrize("schedule", COMPANY_SCHEDULES, ids=lambda s: s["name_suffix"])
def test_no_schedule_asks_for_a_company_field_that_does_not_exist(schedule):
    """The audit was told to update `security_score`; no such field exists, so the agent built one."""
    asked = set(re.findall(r"Company Graph (\w+_score)\b", schedule["instruction"]))
    assert asked <= set(Company.model_fields)


@pytest.mark.parametrize("schedule", _SCANS, ids=lambda s: s["name_suffix"])
def test_a_scan_does_not_ask_for_a_github_issue(schedule):
    """Agents have no tool to create an issue, and a scheduled scan normally cannot list them."""
    text = schedule_instruction(Company(id="co_x", name="Acme", domain="acme.test"), schedule)
    assert "issue" not in text.lower()


@pytest.mark.parametrize("schedule", COMPANY_SCHEDULES, ids=lambda s: s["name_suffix"])
def test_a_schedule_names_the_company_in_its_addresses(schedule):
    text = schedule_instruction(Company(id="co_x", name="Acme", domain="acme.test"), schedule)
    assert "{company_id}" not in text


async def test_the_health_check_names_the_company_and_asks_for_a_report(monkeypatch):
    import services.company_agency as ca
    import services.company_graph_store as cgs
    from agent.agency import Agency

    class _Store:
        async def list_companies(self, limit=100):
            return [Company(id="co_health", name="Acme", domain="acme.test")]

    class _Agency:
        async def activate_company(self, *args, **kwargs):
            return {}

    monkeypatch.setattr(cgs, "get_company_graph_store", lambda: _Store())
    monkeypatch.setattr(ca, "get_company_agency_service", lambda: _Agency())
    agency = Agency.__new__(Agency)
    agency._cycle_count = 3
    (check,) = await agency._company_directives({})
    assert check.title == "Health: Acme"
    assert "/api/company/co_health" in check.instruction and "{cid}" not in check.instruction
    assert "GitHub issue" not in check.instruction and "report" in check.instruction
