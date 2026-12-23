"""tests/test_hoody_sandbox.py — sandboxes on the operator's Hoody server over SSH.

The end-to-end test starts a real SSH server in-process (asyncssh) whose sessions
run commands on this machine, so the provider drives a real Docker daemon through
a real SSH connection with a pinned host key. It is skipped where Docker is absent.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from dataclasses import replace

import pytest

asyncssh = pytest.importorskip("asyncssh")

from packages.config import control_overrides  # noqa: E402
from packages.config.control_catalogue import CONTROLS  # noqa: E402
from runtimes.quarantine import is_e2b_account_refusal  # noqa: E402
from services import e2b_config, hoody_sandbox, sandbox_providers  # noqa: E402
from services.e2b_config import E2BConfig  # noqa: E402


def _docker_up() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=10).returncode == 0  # nosec B603 B607
    except (OSError, subprocess.TimeoutExpired):
        return False


async def _run_locally(process) -> None:  # noqa: ANN001
    stdin = b""
    while True:
        chunk = await process.stdin.read(65536)
        if not chunk:
            break
        stdin += chunk
    proc = await asyncio.create_subprocess_shell(
        process.command, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate(stdin)
    process.stdout.write(out)
    process.stderr.write(err)
    process.exit(proc.returncode)


@pytest.fixture
async def ssh_box():
    """A local SSH server; yields (config, wrong_host_key)."""
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    server = await asyncssh.create_server(
        asyncssh.SSHServer, "127.0.0.1", 0, server_host_keys=[host_key],
        authorized_client_keys=asyncssh.import_authorized_keys(
            client_key.export_public_key().decode()),
        process_factory=_run_locally, encoding=None)
    port = server.sockets[0].getsockname()[1]
    config = E2BConfig(
        api_key=client_key.export_private_key().decode(), template="debian:bookworm-slim",
        provider="hoody", api_url=f"agency@127.0.0.1:{port}",
        ssh_host_key=host_key.export_public_key().decode().strip())
    other = asyncssh.generate_private_key("ssh-ed25519").export_public_key().decode().strip()
    yield config, other
    server.close()
    await server.wait_closed()


@pytest.mark.skipif(not _docker_up(), reason="needs a Docker daemon")
async def test_sandbox_runs_commands_and_files_in_a_container_then_removes_it(ssh_box):
    config, _ = ssh_box
    sb = await hoody_sandbox.open_hoody_sandbox(config)
    name = sb.sandbox_id
    try:
        res = await sb.commands.run("pwd && echo hi >&2 && exit 3", timeout=30)
        assert (res.stdout.strip(), res.stderr.strip(), res.exit_code) == ("/home/user/repo", "hi", 3)
        await sb.files.write("/home/user/repo/a/b.txt", "héllo\n'quoted' $HOME")
        assert await sb.files.read("/home/user/repo/a/b.txt") == "héllo\n'quoted' $HOME"
        with pytest.raises(FileNotFoundError):
            await sb.files.read("/home/user/repo/missing.txt")
        slow = await sb.commands.run("sleep 30", timeout=1)
        assert slow.exit_code == 124  # timed out, and killed inside the container
        left = await sb.commands.run("for f in /proc/[0-9]*/cmdline; do tr '\\0' ' ' < $f; echo; done | grep -c '^sleep 30 $' || true", timeout=10)
        assert left.stdout.strip() == "0"
        bg = await sb.commands.run("sleep 30", background=True)
        assert bg.exit_code == 0
        await sb.set_timeout(600)
        with pytest.raises(NotImplementedError):
            sb.get_host(8000)
    finally:
        await sb.kill()
    gone = subprocess.run(["docker", "ps", "-aq", "--filter", f"name={name}"],
                          capture_output=True, text=True, timeout=30)  # nosec B603 B607
    assert gone.stdout.strip() == ""


async def test_unpinned_or_wrong_host_key_is_refused(ssh_box):
    config, other = ssh_box
    with pytest.raises(RuntimeError, match="HOODY_SSH_HOST_KEY"):
        await hoody_sandbox.open_hoody_sandbox(
            E2BConfig(api_key=config.api_key, provider="hoody", api_url=config.api_url))
    with pytest.raises(asyncssh.HostKeyNotVerifiable):
        await hoody_sandbox.open_hoody_sandbox(
            E2BConfig(api_key=config.api_key, provider="hoody", api_url=config.api_url,
                      ssh_host_key=other))


class _FakeConn:
    """Records commands; ``rm_status`` is what ``docker rm`` exits with, ``run_error`` what
    ``docker run`` raises (as if the reply was lost after Docker acted)."""

    def __init__(self, ps_output: str = "", rm_status: int = 0,
                 run_error: BaseException | None = None) -> None:
        self.ps_output, self.commands, self.closed = ps_output, [], False
        self.rm_status, self.run_error = rm_status, run_error

    def close(self) -> None:
        self.closed = True

    drop = close

    def is_closed(self) -> bool:
        return self.closed

    async def create_process(self, command, **_):  # noqa: ANN001
        self.commands.append(command)
        if "docker run" in command and self.run_error is not None:
            raise self.run_error
        out = self.ps_output.encode() if command.startswith("docker ps") else b""
        status = self.rm_status if command.startswith("docker rm") else 0

        class _Stdin:
            def write(self, data): ...  # noqa: ANN001
            def write_eof(self): ...

        class _Done:
            exit_status, stdout, stderr = status, out, b"no such daemon"

        class _Proc:
            stdin = _Stdin()

            async def wait(self, check=False, timeout=None):  # noqa: ANN001
                return _Done()
        return _Proc()


async def test_reaper_removes_only_old_sandboxes():
    conn = _FakeConn("agency-sbx-old 1000\nagency-sbx-new 9000\njunk\nagency-sbx-x notanumber\n")
    removed = await hoody_sandbox.reap_stale(conn, now=1000 + hoody_sandbox._MAX_AGE_SEC + 1)
    assert removed == 1
    assert conn.commands[-1] == "docker rm -f agency-sbx-old"


async def test_failed_removal_is_reported_not_swallowed():
    conn = _FakeConn("agency-sbx-old 1000\n", rm_status=1)
    with pytest.raises(RuntimeError, match="docker rm failed"):
        await hoody_sandbox.reap_stale(conn, now=1000 + hoody_sandbox._MAX_AGE_SEC + 1)
    sb = hoody_sandbox.HoodySandbox(conn, "agency-sbx-x")
    with pytest.raises(RuntimeError, match="docker rm failed"):
        await sb.kill()
    assert conn.closed  # the SSH connection is released even when removal fails


@pytest.mark.parametrize("error", [asyncio.CancelledError(), ConnectionResetError("lost")])
async def test_interrupted_start_removes_the_container_by_name(monkeypatch, error):
    conn = _FakeConn(run_error=error)

    async def _fake_connect(_config):  # noqa: ANN001
        return conn
    monkeypatch.setattr(hoody_sandbox, "_connect", _fake_connect)
    with pytest.raises(type(error)):
        await hoody_sandbox.open_hoody_sandbox(E2BConfig(api_key="k", provider="hoody"))
    run = next(c for c in conn.commands if "docker run" in c)
    name = run.split("--name ")[1].split()[0]
    assert conn.commands[-1] == f"docker rm -f {name}"
    assert conn.closed


@pytest.mark.skipif(not _docker_up(), reason="needs a Docker daemon")
async def test_a_dropped_connection_neither_loses_nor_leaks_the_sandbox(ssh_box):
    """Production left 16 of 17 sandboxes running after their tasks (2026-12-22)."""
    sb = await hoody_sandbox.open_hoody_sandbox(ssh_box[0])
    await sb.files.write("/home/user/repo/kept.txt", "still here")
    sb._conn._conn.abort()
    await asyncio.sleep(0.2)
    assert await sb.files.read("/home/user/repo/kept.txt") == "still here"
    sb._conn._conn.abort()
    await asyncio.sleep(0.2)
    await sb.kill()
    conn = await hoody_sandbox._connect(ssh_box[0])
    left = await hoody_sandbox._ssh(conn, [
        "docker", "ps", "-aq", "--filter", f"name={sb.sandbox_id}"])
    conn.close()
    assert left.stdout.strip() == ""


async def test_a_command_after_close_fails_instead_of_reconnecting(monkeypatch):
    late = _FakeConn()

    async def _slow_connect(_config):  # noqa: ANN001
        await asyncio.sleep(0.05)
        return late
    monkeypatch.setattr(hoody_sandbox, "_connect", _slow_connect)
    link = hoody_sandbox._Link(None, _FakeConn())
    link.drop()
    racing = asyncio.create_task(link.create_process("true"))
    await asyncio.sleep(0.01)
    link.close()
    with pytest.raises(ConnectionError):
        await racing
    assert late.closed and late.commands == []
    with pytest.raises(ConnectionError):
        await link.create_process("true")


async def test_removal_is_retried_on_a_new_connection(monkeypatch):
    first, second = _FakeConn(rm_status=1), _FakeConn()

    async def _fake_connect(_config):  # noqa: ANN001
        return second
    monkeypatch.setattr(hoody_sandbox, "_connect", _fake_connect)
    await hoody_sandbox.HoodySandbox(hoody_sandbox._Link(None, first), "agency-sbx-x").kill()
    assert first.closed and second.commands == ["docker rm -f agency-sbx-x"] and second.closed


@pytest.mark.skipif(not _docker_up(), reason="needs a Docker daemon")
async def test_the_cap_holds_under_concurrent_opens_and_a_closed_sandbox_frees_its_slot(
        ssh_box, monkeypatch):
    config = replace(ssh_box[0], max_sandboxes=1, memory_mb=256)
    monkeypatch.setattr(hoody_sandbox, "_LABEL", "agency.sandbox.captest")
    monkeypatch.setattr(hoody_sandbox, "_SLOT_POLL_SEC", 0.2)
    monkeypatch.setattr(hoody_sandbox, "_SLOT_WAIT_SEC", 3)
    results = await asyncio.gather(
        *(hoody_sandbox.open_hoody_sandbox(config) for _ in range(3)), return_exceptions=True)
    opened = [r for r in results if isinstance(r, hoody_sandbox.HoodySandbox)]
    refused = [r for r in results if isinstance(r, RuntimeError)]
    try:
        assert (len(opened), len(refused)) == (1, 2), results
        assert "HOODY_MAX_SANDBOXES" in str(refused[0])
        # A busy server is not a quota or account refusal: it must not be benched for it.
        assert not sandbox_providers._is_quota_refusal(refused[0])
        assert not is_e2b_account_refusal(refused[0])
        limit = await hoody_sandbox._ssh(opened[0]._conn, [
            "docker", "inspect", "-f", "{{.HostConfig.Memory}}", opened[0].sandbox_id])
        assert limit.stdout.strip() == str(256 * 1024 * 1024)
        waiting = asyncio.create_task(hoody_sandbox.open_hoody_sandbox(config))
        await asyncio.sleep(0.5)
        assert not waiting.done()
    finally:
        for sb in opened:
            await sb.kill()
    await (await waiting).kill()


@pytest.mark.skipif(not _docker_up(), reason="needs a Docker daemon")
async def test_an_abandoned_sandbox_removes_itself_and_keepalive_postpones_it(ssh_box):
    # The deadline counts whole clock seconds: a 1 s life can end while the container starts.
    config = replace(ssh_box[0], timeout_sec=5)
    kept, orphan = [await hoody_sandbox.open_hoody_sandbox(config) for _ in range(2)]
    try:
        await kept.set_timeout(120)
        for _ in range(40):
            await asyncio.sleep(0.5)
            names = (await hoody_sandbox._ssh(kept._conn, [
                "docker", "ps", "-a", "--format", "{{.Names}}"])).stdout.split()
            if orphan.sandbox_id not in names:
                break
        assert orphan.sandbox_id not in names
        assert kept.sandbox_id in names
    finally:
        await kept.kill()
        await orphan.kill()  # already gone: closing it still succeeds


def test_limits_come_from_live_controls_and_bad_values_fall_back(monkeypatch):
    for var, value in {"SANDBOX_PROVIDER": "hoody", "E2B_ENABLED": "true", "HOODY_SSH_HOST": "box",
                       "HOODY_SSH_KEY": "k"}.items():
        monkeypatch.setenv(var, value)
    for key in ("HOODY_MAX_SANDBOXES", "HOODY_SANDBOX_MEMORY_MB"):
        monkeypatch.delenv(key, raising=False)

    def limits() -> tuple[int, int]:
        cfg = e2b_config.resolve_sandbox_configs()[0]
        return cfg.max_sandboxes, cfg.memory_mb

    specs = [next(c for c in CONTROLS if c.key == k)
             for k in ("HOODY_MAX_SANDBOXES", "HOODY_SANDBOX_MEMORY_MB")]
    assert limits() == tuple(int(s.default) for s in specs) == (2, 1024)
    assert all(s.live for s in specs)

    applied, base = dict(control_overrides._applied), dict(os.environ)
    try:
        control_overrides.apply_overrides(
            {**applied, "HOODY_MAX_SANDBOXES": "0", "HOODY_SANDBOX_MEMORY_MB": "512"})
        assert limits() == (0, 512)
    finally:
        control_overrides.apply_overrides(applied)
        for key in ("HOODY_MAX_SANDBOXES", "HOODY_SANDBOX_MEMORY_MB"):
            if key not in base:
                os.environ.pop(key, None)
    monkeypatch.setenv("HOODY_MAX_SANDBOXES", "lots")
    monkeypatch.setenv("HOODY_SANDBOX_MEMORY_MB", "5")
    assert limits() == (2, 1024)


def test_parse_target():
    assert hoody_sandbox.parse_target("1.2.3.4") == hoody_sandbox.HoodyTarget("1.2.3.4", 22, "agency")
    assert hoody_sandbox.parse_target("root@box:2222") == hoody_sandbox.HoodyTarget("box", 2222, "root")
    for bad in ("", "u@", "box:0", "box:x"):
        with pytest.raises(ValueError):
            hoody_sandbox.parse_target(bad)


def test_hoody_leads_the_chain_only_when_host_and_key_are_set(monkeypatch):
    for var in ("SANDBOX_PROVIDER", "FREESTYLE_API_KEY", "DAYTONA_API_KEY",
                "INSTABOX_API_KEY", "HOODY_SSH_HOST", "HOODY_SSH_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("E2B_ENABLED", "true")
    monkeypatch.setenv("E2B_API_KEY", "e2b_dummy")
    monkeypatch.setenv("HOODY_SSH_KEY", "-----BEGIN KEY-----\\nabc\\n-----END KEY-----")
    assert e2b_config.sandbox_providers() == ["e2b"]  # a key without a host is not enough

    monkeypatch.setenv("HOODY_SSH_HOST", "agency@box")
    monkeypatch.setenv("HOODY_SSH_HOST_KEY", "ssh-ed25519 AAAA")
    monkeypatch.setenv("HOODY_SANDBOX_IMAGE", "python:3.12")
    assert e2b_config.sandbox_providers() == ["hoody", "e2b"]
    cfg = e2b_config.resolve_sandbox_configs()[0]
    assert (cfg.provider, cfg.api_url, cfg.ssh_host_key, cfg.template) == (
        "hoody", "agency@box", "ssh-ed25519 AAAA", "python:3.12")
    assert cfg.api_key == "-----BEGIN KEY-----\nabc\n-----END KEY-----"  # \n escapes restored
    assert "abc" not in repr(cfg)
    assert sandbox_providers.get_opener("hoody") is not None
