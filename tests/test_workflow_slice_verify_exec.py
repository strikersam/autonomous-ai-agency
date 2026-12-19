"""Regression: PhaseRunner.run_slice_verify actually executes its commands.

``workflow/phases.py`` called ``shlex.split`` without importing ``shlex``, so
every verification command failed with ``NameError`` and every slice was
reported as failing verification regardless of the real command result.
"""
from __future__ import annotations

import json
import sys

import pytest

from workflow import phases
from workflow.artifact_store import ArtifactStore
from workflow.models import ModelRoutingConfig, Slice
from workflow.phases import PhaseRunner


@pytest.fixture(autouse=True)
def _passing_mandatory_check(monkeypatch):
    """The tmp workspace has no test suite, so stand in a passing mandatory check."""
    monkeypatch.setattr(
        phases, "_MANDATORY_VERIFY_COMMAND", f'"{sys.executable}" -c "print(\'mandatory-ok\')"',
    )


def _runner(tmp_path) -> PhaseRunner:
    store = ArtifactStore(artifacts_root=tmp_path / "arts", db_path=tmp_path / "arts.db")
    return PhaseRunner(ollama_base="http://localhost:0", artifact_store=store, workspace_root=tmp_path)


def _slice() -> Slice:
    return Slice(slice_id="sl_abc123", run_id="run_1", index=1, title="t", description="d")


async def _verify(tmp_path, monkeypatch, commands: list[str]):
    runner = _runner(tmp_path)

    async def fake_call_model(self, model, role, user_message):  # noqa: ARG001
        return json.dumps(commands)

    monkeypatch.setattr(PhaseRunner, "_call_model", fake_call_model)
    return await runner.run_slice_verify(
        run_id="run_1", sl=_slice(), routing=ModelRoutingConfig(), workspace_root=tmp_path,
    )


@pytest.mark.asyncio
async def test_passing_command_yields_passing_check(tmp_path, monkeypatch):
    cmd = f'"{sys.executable}" -c "print(\'slice-ok\')"'
    check = await _verify(tmp_path, monkeypatch, [cmd])

    assert "NameError" not in check.stderr
    assert "is not defined" not in check.stderr
    assert check.exit_code == 0
    assert check.passed is True
    assert "slice-ok" in check.stdout


@pytest.mark.asyncio
async def test_failing_command_reports_its_real_exit_code(tmp_path, monkeypatch):
    cmd = f'"{sys.executable}" -c "import sys; sys.exit(3)"'
    check = await _verify(tmp_path, monkeypatch, [cmd])

    assert check.exit_code == 3
    assert check.passed is False


@pytest.mark.asyncio
async def test_command_does_not_block_the_event_loop(tmp_path, monkeypatch):
    import asyncio

    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.05)
            ticks += 1

    cmd = f'"{sys.executable}" -c "import time; time.sleep(0.6)"'
    task = asyncio.create_task(ticker())
    try:
        check = await _verify(tmp_path, monkeypatch, [cmd])
    finally:
        task.cancel()

    assert check.passed is True
    assert ticks >= 3


@pytest.mark.asyncio
async def test_model_commands_cannot_replace_the_mandatory_check(tmp_path, monkeypatch):
    """A verifier reply of ["true"] must not skip the mandatory check and pass the slice."""
    monkeypatch.setattr(
        phases, "_MANDATORY_VERIFY_COMMAND", f'"{sys.executable}" -c "import sys; sys.exit(4)"',
    )
    check = await _verify(tmp_path, monkeypatch, ["true"])

    assert check.exit_code == 4
    assert check.passed is False


@pytest.mark.asyncio
async def test_mandatory_check_runs_alongside_model_commands(tmp_path, monkeypatch):
    cmd = f'"{sys.executable}" -c "print(\'extra-ok\')"'
    check = await _verify(tmp_path, monkeypatch, [cmd])

    assert check.passed is True
    assert "mandatory-ok" in check.stdout
    assert "extra-ok" in check.stdout
