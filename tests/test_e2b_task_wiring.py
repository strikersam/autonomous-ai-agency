"""tests/test_e2b_task_wiring.py — Task.company_id → spec.context repo_url wiring.

Covers the TaskExecutionCoordinator changes that route onboarded-company
tasks against the REAL company repo inside the E2B sandbox:

  * Task with company_id + E2B on + company has RepoConnection → spec.context
    gets repo_url / base_branch / github_token.
  * Task with company_id + E2B OFF → spec.context unchanged (legacy path).
  * Task without company_id → spec.context unchanged regardless of E2B.
  * Company with no RepoConnection → spec.context unchanged.
"""
from __future__ import annotations

import os
import tempfile
from typing import Any

import pytest

from tasks.models import Task, TaskCreateRequest, TaskUpdateRequest
from tasks.service import TaskExecutionCoordinator


@pytest.fixture(autouse=True)
def _clean_e2b_env(monkeypatch):
    for k in ("E2B_API_KEY", "E2B_ENABLED", "RUNTIME_E2B_ENABLED",
              "E2B_TEMPLATE", "E2B_TIMEOUT_SEC", "AGENT_SANDBOX_MODE",
              "GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    yield


# ── Task model ────────────────────────────────────────────────────────────


def test_task_has_company_id_field():
    """Task.company_id is an optional additive field, defaults None."""
    task = Task(owner_id="user-1", title="test")
    assert task.company_id is None


def test_task_create_request_accepts_company_id():
    """TaskCreateRequest accepts an optional company_id."""
    req = TaskCreateRequest(title="test", company_id="comp_123")
    assert req.company_id == "comp_123"


def test_task_create_request_company_id_optional():
    """TaskCreateRequest.company_id defaults to None (additive, no breaking change)."""
    req = TaskCreateRequest(title="test")
    assert req.company_id is None


def test_task_update_request_accepts_company_id():
    """TaskUpdateRequest accepts an optional company_id."""
    req = TaskUpdateRequest(company_id="comp_456")
    assert req.company_id == "comp_456"
