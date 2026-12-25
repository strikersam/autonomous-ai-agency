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
    assert "Open one pull request" in _text(seo) and "change no files" not in _text(seo)


@pytest.mark.parametrize("schedule", COMPANY_SCHEDULES, ids=lambda s: s["name_suffix"])
def test_no_schedule_asks_for_a_company_field_that_does_not_exist(schedule):
    """The audit was told to update `security_score`; no such field exists, so the agent built one."""
    asked = set(re.findall(r"Company Graph (\w+_score)\b", schedule["instruction"]))
    assert asked <= set(Company.model_fields)
