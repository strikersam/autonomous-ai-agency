"""Every merge is checked to be live, and a dropped deploy is asked for again.

History: Render auto-deployed local-llm-server on every push to master, and
this workflow once also fired the deploy hook on the same push (two builds per
merge, 2026-10-08). On 2026-11-27 auto-deploy was switched off entirely to save
the free plan's monthly quota: about 100 deploys between 2026-11-02 and
2026-11-16 (every merge, dependabot included) restarted the agency every ~3.4 h,
and Render suspended the workspace for "Monthly Quota Exceeded" on 2026-11-16.
The workflow then ran only on a manual dispatch, fired the hook and verified.
Since 2026-12 the backend runs on Altare, which deploys from master itself, but it
dropped two merges without a trace (#2227 and #2234), so the workflow now runs on
every push and fires Altare's deploy hook once, only when the commit is not serving.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "deploy-backend.yml"


def _spec() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _triggers() -> dict:
    spec = _spec()
    return spec.get("on") or spec.get(True)  # PyYAML parses a bare `on:` as True


def _steps() -> dict[str, dict]:
    return {s["name"]: s for s in _spec()["jobs"]["deploy"]["steps"]}


OLD, NEW, EARLIER = "a" * 40, "b" * 40, "c" * 40

_CURL = """#!/bin/sh
case "$*" in
  *POST*) echo x >> "$STATE/fired"; [ "$HOOK_WORKS" = 1 ] && echo "$MASTER" > "$STATE/live"; printf '%s' "$HOOK_CODE" ;;
  *)
    n=$(($(cat "$STATE/asked" 2>/dev/null || echo 0) + 1)); echo "$n" > "$STATE/asked"
    if [ "$n" -le "$ODD_ANSWERS" ]; then printf '%s' "$ODD_BODY"
    else printf '{"commit":"%s"}' "$(cat "$STATE/live")"; fi ;;
esac
"""


_GIT = """#!/bin/sh
n=$(($(cat "$STATE/looked" 2>/dev/null || echo 0) + 1)); echo "$n" > "$STATE/looked"
if [ "$n" -gt "$MOVES_AFTER" ]; then sha="$MASTER"; else sha="$EXPECTED_FIRST"; fi
printf "%s\\trefs/heads/master\\n" "$sha"
"""


def _run(tmp_path: Path, *, live: str, hook: str = "https://hook.test/secret-part", works: bool = True,
         expected: str = NEW, odd: tuple[int, str] = (0, ""), moves_after: int = 0,
         code: str = "200") -> tuple[subprocess.CompletedProcess, int]:
    """Run the workflow's own script with stand-ins for the network and the clock."""
    if os.name == "nt" or not all(map(shutil.which, ("bash", "jq", "timeout"))):
        pytest.skip("needs a Unix bash, jq and timeout")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    for name, body in {
        "curl": _CURL,
        "sleep": "#!/bin/sh\n",
        "git": _GIT,
    }.items():
        (bin_dir / name).write_text(body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    (tmp_path / "live").write_text(live, encoding="utf-8")
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "STATE": str(tmp_path), "MASTER": NEW,
        "HOOK_WORKS": "1" if works else "0", "HOOK_CODE": code, "EXPECTED_SHA": expected, "DEPLOY_HOOK": hook,
        "ODD_ANSWERS": str(odd[0]), "ODD_BODY": odd[1],
        "MOVES_AFTER": str(moves_after), "EXPECTED_FIRST": expected, "REPO_URL": "https://repo.test", "HEALTH_URL": "https://health.test",
    }
    script = _steps()["Verify the new build is actually live"]["run"]
    done = subprocess.run(  # nosec B603 B607 - fixed argv, stand-ins only
        ["bash", "-e", "-c", script], env=env, capture_output=True, text=True, timeout=60)
    fired = tmp_path / "fired"
    return done, len(fired.read_text().split()) if fired.exists() else 0


def test_every_merge_is_checked() -> None:
    """The schedule catches merges made with GITHUB_TOKEN, which start no push run."""
    assert set(_triggers()) == {"push", "schedule", "workflow_dispatch"}
    assert _triggers()["push"] == {"branches": ["master"]}


def test_a_live_commit_passes_without_another_deploy(tmp_path: Path) -> None:
    done, fired = _run(tmp_path, live=NEW)
    assert (done.returncode, fired) == (0, 0), done.stdout


def test_a_dropped_deploy_is_asked_for_once_and_then_passes(tmp_path: Path) -> None:
    done, fired = _run(tmp_path, live=OLD)
    assert (done.returncode, fired) == (0, 1), done.stdout
    assert "secret-part" not in done.stdout + done.stderr
    # Six minutes: a normal deploy must get its time before it is asked for again.
    assert done.stdout.count("still the old build") == 12


def test_a_deploy_that_never_comes_fails_after_one_request(tmp_path: Path) -> None:
    done, fired = _run(tmp_path, live=OLD, works=False)
    assert (done.returncode, fired) == (1, 1), done.stdout


@pytest.mark.parametrize(("code", "said"), [
    ("200", "asked it again (HTTP 200)"), ("403", "request (HTTP 403)"), ("000", "hook did not answer")])
def test_the_run_says_whether_altare_took_the_request(tmp_path: Path, code: str, said: str) -> None:
    done, fired = _run(tmp_path, live=OLD, works=False, code=code)
    assert (done.returncode, fired) == (1, 1), done.stdout
    assert said in done.stdout
    assert ("asked it again" in done.stdout) == (code == "200")
    assert ("refused" in done.stdout) == (code == "403")


def test_without_the_hook_a_dropped_deploy_still_fails(tmp_path: Path) -> None:
    done, fired = _run(tmp_path, live=OLD, hook="")
    assert (done.returncode, fired) == (1, 0)
    assert "ALTARE_DEPLOY_HOOK_URL is not set" in done.stdout


def test_a_newer_merge_replaces_the_expected_commit(tmp_path: Path) -> None:
    done, fired = _run(tmp_path, live=NEW, expected=OLD)
    assert (done.returncode, fired) == (0, 0), done.stdout


@pytest.mark.parametrize("body", ["<html>starting</html>", '{"commit":"aaa', '{"status":"ok"}'])
def test_an_odd_answer_neither_ends_the_check_nor_passes_it(tmp_path: Path, body: str) -> None:
    done, fired = _run(tmp_path, live=OLD, works=False, odd=(2, body))
    assert (done.returncode, fired) == (1, 1), done.stdout


@pytest.mark.parametrize("body", ["", '{"status":"ok"}'])
def test_no_known_commit_fails_without_asking_for_a_deploy(tmp_path: Path, body: str) -> None:
    """Nothing shows that the old build is serving, so nothing is deployed on a guess."""
    done, fired = _run(tmp_path, live=OLD, odd=(99, body))
    assert (done.returncode, fired) == (1, 0), done.stdout
    assert "Could not confirm" in done.stdout


def test_a_late_merge_gets_the_full_time_and_its_own_request(tmp_path: Path) -> None:
    done, fired = _run(tmp_path, live=OLD, works=False, expected=EARLIER, moves_after=14)
    assert (done.returncode, fired) == (1, 2), done.stdout
    assert done.stdout.count("still the old build") == 14 + 40


def test_a_backend_that_deploys_itself_is_given_time_and_never_asked(tmp_path: Path) -> None:
    """It waits for its running tasks; a request from here would cut them off."""
    body = '{"commit":"%s","deploys_when_quiet":true}' % OLD
    done, fired = _run(tmp_path, live=NEW, odd=(130, body))
    assert (done.returncode, fired) == (0, 0), done.stdout
    done, fired = _run(tmp_path / "never", live=OLD, odd=(999, body))
    assert (done.returncode, fired) == (1, 0), done.stdout


def test_the_check_reads_the_altare_backend() -> None:
    verify = _steps()["Verify the new build is actually live"]
    assert "if" not in verify
    assert "go.altare.global/api/health" in verify["env"]["HEALTH_URL"]
    assert "onrender.com" not in WORKFLOW.read_text(encoding="utf-8")
