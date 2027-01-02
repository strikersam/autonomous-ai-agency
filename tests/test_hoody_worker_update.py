"""The task worker's update must not cut off running tasks (deploy/hoody)."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

HOODY = Path(__file__).resolve().parents[1] / "deploy" / "hoody"
# The longest one task run may take on the live platform (TASK_EXECUTION_TIMEOUT_SEC=3600).
LONGEST_RUN_MINUTES = 60


def _worker() -> dict:
    return yaml.safe_load((HOODY / "worker.yml").read_text(encoding="utf-8"))["services"]["worker"]


def _minutes(value: str) -> int:
    match = re.fullmatch(r"(\d+)(m|min|h)", value)
    assert match, value
    return int(match[1]) * (60 if match[2] == "h" else 1)


def _unit(name: str, key: str) -> list[str]:
    text = (HOODY / name).read_text(encoding="utf-8")
    return re.findall(rf"^{key}=(.+)$", text, re.MULTILINE)


def test_the_old_worker_waits_longer_than_one_run_may_take() -> None:
    worker = _worker()
    finish = int(worker["environment"]["WORKER_FINISH_MINUTES"])
    assert finish > LONGEST_RUN_MINUTES
    assert _minutes(worker["stop_grace_period"]) > finish


def test_systemd_does_not_end_an_update_that_still_waits() -> None:
    grace = _minutes(_worker()["stop_grace_period"])
    limit = _minutes(_unit("agency-worker-update.service", "TimeoutStartSec")[0])
    assert limit >= grace + 30  # the image build comes first


def test_the_worker_updates_once_a_night_and_not_after_every_merge() -> None:
    timer = "agency-worker-update.timer"
    calendar = _unit(timer, "OnCalendar")
    assert len(calendar) == 1
    assert re.fullmatch(r"\*-\*-\* 0[1-3]:\d\d:00 UTC", calendar[0])
    assert not _unit(timer, "OnUnitInactiveSec") and not _unit(timer, "OnBootSec")
