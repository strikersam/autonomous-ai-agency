"""The MCP workspace must never expose the GitHub token or server secrets.

Regression tests for three leaks in ``mcp_server/workspace.py``:

* ``clone()`` / ``push()`` put the token in the remote URL, so it appeared in
  the git argv (readable via ``/proc/<pid>/cmdline``) and in ``.git/config``.
* git error text could echo the credential back to the caller.
* ``run_command()`` ran an agent-chosen command with the whole server
  environment (``MCP_SECRET_TOKEN``, ``GITHUB_TOKEN``, provider keys).

The token below is a fake placeholder, never a real credential.
"""
from __future__ import annotations

import asyncio
import base64
import os
import subprocess
from pathlib import Path

import pytest

import mcp_server.workspace as ws_mod
from mcp_server.workspace import Workspace

_FAKE_TOKEN = "ghp_FAKEtestTOKEN0123456789abcdef"
_FAKE_BASIC = base64.b64encode(f"x-access-token:{_FAKE_TOKEN}".encode()).decode()
_REPO = "https://github.com/example-owner/example-repo.git"


@pytest.fixture
def workspaces(tmp_path, monkeypatch):
    root = tmp_path / "workspaces"
    root.mkdir()
    monkeypatch.setattr(ws_mod, "WORKSPACE_BASE", root)
    monkeypatch.setenv("GITHUB_TOKEN", _FAKE_TOKEN)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    return root


class _Recorder:
    """Stand-in for ``_run`` that records argv/env and returns canned results."""

    def __init__(self, results: dict[str, tuple[int, str, str]] | None = None) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, str] | None]] = []
        self.results = results or {}

    async def __call__(self, *args, cwd, timeout=120, env=None):
        self.calls.append((args, env))
        for prefix, result in self.results.items():
            if " ".join(args).startswith(prefix):
                return result
        return 0, "", ""


def _assert_token_not_in_argv(recorder: _Recorder) -> None:
    for args, _env in recorder.calls:
        for arg in args:
            assert _FAKE_TOKEN not in arg, f"token in argv: {args[:3]}..."
            assert _FAKE_BASIC not in arg, f"auth header in argv: {args[:3]}..."


def _auth_env_present(recorder: _Recorder, verb: str) -> bool:
    for args, env in recorder.calls:
        if args[:2] == ("git", verb) and env:
            if any(_FAKE_BASIC in v for v in env.values()):
                return True
    return False


# ── argv ────────────────────────────────────────────────────────────────


def test_clone_keeps_token_out_of_argv(workspaces, monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(ws_mod, "_run", rec)
    asyncio.run(Workspace("argv-clone").clone(_REPO, "main"))
    _assert_token_not_in_argv(rec)
    clone_args = next(a for a, _ in rec.calls if a[:2] == ("git", "clone"))
    assert _REPO in clone_args, "clone must use the token-free URL"
    assert _auth_env_present(rec, "clone"), "token must reach git via the environment"


def test_push_keeps_token_out_of_argv(workspaces, monkeypatch):
    rec = _Recorder({"git remote get-url": (0, _REPO + "\n", "")})
    monkeypatch.setattr(ws_mod, "_run", rec)
    ws = Workspace("argv-push")
    ws.ensure()
    asyncio.run(ws.push("feature/x"))
    _assert_token_not_in_argv(rec)
    assert not any(a[:3] == ("git", "remote", "set-url") for a, _ in rec.calls)
    assert _auth_env_present(rec, "push"), "token must reach git via the environment"


def test_non_github_remote_gets_no_credentials(workspaces, monkeypatch):
    rec = _Recorder({"git remote get-url": (0, "https://gitlab.example/o/r.git\n", "")})
    monkeypatch.setattr(ws_mod, "_run", rec)
    ws = Workspace("argv-other")
    ws.ensure()
    asyncio.run(ws.push())
    for _args, env in rec.calls:
        assert not env or not any(_FAKE_BASIC in v for v in env.values())


# ── error text ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("leak", [_FAKE_TOKEN, _FAKE_BASIC])
def test_clone_error_is_scrubbed(workspaces, monkeypatch, leak):
    err = f"fatal: unable to access 'https://{leak}@github.com/': Authorization: Basic {leak}"
    monkeypatch.setattr(ws_mod, "_run", _Recorder({"git clone": (128, "", err)}))
    with pytest.raises(RuntimeError) as exc:
        asyncio.run(Workspace("err-clone").clone(_REPO, "main"))
    assert leak not in str(exc.value)
    assert "git clone failed" in str(exc.value)


@pytest.mark.parametrize("leak", [_FAKE_TOKEN, _FAKE_BASIC])
def test_push_error_is_scrubbed(workspaces, monkeypatch, leak):
    rec = _Recorder({
        "git remote get-url": (0, _REPO + "\n", ""),
        "git push": (1, "", f"remote: denied for {leak}"),
    })
    monkeypatch.setattr(ws_mod, "_run", rec)
    ws = Workspace("err-push")
    ws.ensure()
    with pytest.raises(RuntimeError) as exc:
        asyncio.run(ws.push("main"))
    assert leak not in str(exc.value)
    assert "git push failed" in str(exc.value)


# ── .git/config on a real repository ───────────────────────────────────


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True)  # nosec B603 B607 - fixed git argv, no shell


@pytest.fixture
def github_redirect(tmp_path, monkeypatch, workspaces):
    """Serve https://github.com/example-owner/example-repo.git from a local bare repo.

    ``url.<base>.insteadOf`` rewrites both the clean and the token-bearing URL
    form, so the real git commands run end to end with no network access.
    """
    bare_root = tmp_path / "remote"
    bare = bare_root / "example-owner" / "example-repo.git"
    bare.parent.mkdir(parents=True)
    _git("init", "--bare", "-b", "main", str(bare), cwd=tmp_path)
    seed = tmp_path / "seed"
    _git("init", "-b", "main", str(seed), cwd=tmp_path)
    (seed / "README.md").write_text("seed\n")
    _git("add", "README.md", cwd=seed)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "seed", cwd=seed)
    _git("push", str(bare), "main", cwd=seed)

    cfg = tmp_path / "gitconfig"
    base = bare_root.as_uri() + "/"
    cfg.write_text(
        "[user]\n\tname = t\n\temail = t@t\n"
        f'[url "{base}"]\n'
        "\tinsteadOf = https://github.com/\n"
        f"\tinsteadOf = https://{_FAKE_TOKEN}@github.com/\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return bare


def _snapshotting_run(snapshots: list[str], ws: Workspace):
    real_run = ws_mod._run

    async def run(*args, cwd, timeout=120, env=None):
        result = await real_run(*args, cwd=cwd, timeout=timeout, env=env)
        cfg = ws.root / ".git" / "config"
        if cfg.exists():
            snapshots.append(cfg.read_text())
        return result

    return run


def test_git_config_never_holds_token_during_clone_and_push(github_redirect, monkeypatch):
    ws = Workspace("real-git")
    snapshots: list[str] = []
    monkeypatch.setattr(ws_mod, "_run", _snapshotting_run(snapshots, ws))

    asyncio.run(ws.clone(_REPO, "main"))
    (ws.root / "new.txt").write_text("change\n")
    asyncio.run(ws.commit("add file", ["new.txt"]))
    asyncio.run(ws.create_branch("feature-x"))
    asyncio.run(ws.push("feature-x"))

    assert snapshots, "expected .git/config to be observed"
    for text in snapshots:
        assert _FAKE_TOKEN not in text
        assert _FAKE_BASIC not in text
    branches = subprocess.run(  # nosec B603 B607 - fixed git argv, no shell
        ["git", "branch", "--list", "feature-x"], cwd=str(github_redirect),
        capture_output=True, text=True, check=True,
    ).stdout
    assert "feature-x" in branches, "push must still reach the remote"


# ── child environment ───────────────────────────────────────────────────

_SECRET_VARS = {
    "MCP_SECRET_TOKEN": "s1",
    "GH_PAT": "s3",
    "GH_TOKEN": "s4",
    "NVIDIA_API_KEY": "s5",
    "JWT_SECRET": "s6",
    "ADMIN_PASSWORD": "s7",
    "AWS_BEARER_TOKEN_BEDROCK": "s8",
    "AWS_SECRET_ACCESS_KEY": "s9",
    "MONGO_URL": "mongodb://u:p@db/x",
}
_KEPT_VARS = {"MCP_TEST_HARMLESS_SETTING": "keep-me", "LANG": "C.UTF-8"}


def _parse_env(dump: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in dump.splitlines():
        name, sep, value = line.partition("=")
        if sep:
            out[name] = value
    return out


@pytest.mark.skipif(os.name == "nt", reason="uses POSIX `env`")
def test_run_command_child_env_drops_secrets(workspaces, monkeypatch):
    for name, value in {**_SECRET_VARS, **_KEPT_VARS}.items():
        monkeypatch.setenv(name, value)
    ws = Workspace("env-check")
    ws.ensure()
    result = asyncio.run(ws.run_command("env"))
    assert result["exit_code"] == 0
    child = _parse_env(result["stdout"])
    for name in [*_SECRET_VARS, "GITHUB_TOKEN"]:
        assert name not in child, f"{name} leaked into run_command"
    assert child.get("PATH") == os.environ["PATH"]
    for name, value in _KEPT_VARS.items():
        assert child.get(name) == value


@pytest.mark.skipif(os.name == "nt", reason="uses POSIX `env`")
def test_git_subprocess_env_drops_server_secrets(workspaces, monkeypatch):
    for name, value in _SECRET_VARS.items():
        monkeypatch.setenv(name, value)
    ws = Workspace("env-git")
    ws.ensure()
    _rc, out, _err = asyncio.run(ws_mod._run("env", cwd=ws.root))
    child = _parse_env(out)
    for name in [*_SECRET_VARS, "GITHUB_TOKEN"]:
        assert name not in child, f"{name} leaked into git subprocess env"
    assert child.get("PATH") == os.environ["PATH"]


@pytest.mark.parametrize("name,secret", [
    ("MCP_SECRET_TOKEN", True), ("GITHUB_TOKEN", True), ("GH_PAT", True),
    ("OPENROUTER_API_KEY", True), ("API_KEYS", True), ("SECRET_KEY", True),
    ("CRON_SECRET", True), ("DB_PASSWORD", True), ("REDIS_URL", True),
    ("PATH", False), ("HOME", False), ("LANG", False), ("PYTHONPATH", False),
    ("VIRTUAL_ENV", False), ("NODE_OPTIONS", False), ("GIT_CONFIG_GLOBAL", False),
    ("AGENT_MAX_OUTPUT_TOKENS", False), ("MANPATH", False),
])
def test_secret_env_classification(name, secret):
    assert ws_mod._is_secret_env_name(name) is secret
