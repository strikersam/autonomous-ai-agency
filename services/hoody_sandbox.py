"""services/hoody_sandbox.py — sandboxes on the operator's own Hoody server, over SSH.

Each sandbox is one Docker container on the Hoody box (``deploy/hoody/bootstrap.sh``
installs Docker and puts the ``agency`` SSH user in the ``docker`` group). The
backend connects with ``asyncssh`` and drives the container with ``docker exec``,
so nothing needs to be installed on the box beyond what the bootstrap already set up.

Isolation and capacity (the box is small, so sandboxes must not starve it):

* every container gets memory, CPU and process caps and ``no-new-privileges``;
* at most ``config.max_sandboxes`` run at once, counted on the box itself so every
  backend process shares the cap; an open waits for a slot, then gives up;
* a container exits by itself ``config.timeout_sec`` after the last keepalive, so
  one orphaned by a backend restart frees its slot;
* ``--rm`` deletes its filesystem when it stops, and each open also removes
  sandbox containers older than ``_MAX_AGE_SEC``;
* an open first makes room when the box's disk runs low, and fails when it cannot, so
  the task waits instead of starting in a sandbox it cannot finish in.

The SSH host key is pinned (``HOODY_SSH_HOST_KEY``); without it the provider
refuses to connect rather than trust whatever answers on that address.

Public previews (``get_host``) are not offered: the box serves no per-sandbox
HTTPS route, so the session's best-effort preview returns ``None``.
"""
from __future__ import annotations

import asyncio
import logging
import shlex
import time
import uuid
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("qwen-proxy")

_WORKDIR = "/home/user/repo"
_LABEL = "agency.sandbox"
_DEFAULT_IMAGE = "python:3.12-bookworm"  # Python, git, curl and bash; about 1 GB
_MAX_AGE_SEC = 2 * 3600  # far past one task attempt (600 s by default)
_START_TIMEOUT_SEC = 600  # the first open pulls the image
_LIMITS = ("--cpus", "1", "--pids-limit", "512", "--security-opt", "no-new-privileges")
_SLOT_WAIT_SEC = 120  # how long an open waits for a free slot
_SLOT_POLL_SEC = 3
_MIN_FREE_MB = 2048  # below this an open cleans up first; a repo with its packages needs about 1 GB
_BUSY_EXIT = 75  # EX_TEMPFAIL, from _ADMIT when no slot is free

# Counting and starting under one non-blocking lock: two opens that both counted
# before either started would overshoot the cap. $1 = cap, $2 = label, rest = command.
_ADMIT = f"""max=$1; label=$2; shift 2
exec 9>"${{HOME:-/tmp}}/.agency-sandbox.lock" || exit 1
flock -n 9 || exit {_BUSY_EXIT}
running=$(docker ps -q --filter "label=$label") || exit 1
[ "$(printf %s "$running" | grep -c .)" -lt "$max" ] || exit {_BUSY_EXIT}
exec "$@"
"""

# The deadline is replaced with mv, so the container's main loop never reads a
# half-written file; $$ keeps two refreshes at once apart. $1 = seconds from now.
_DEADLINE = "/run/agency-deadline"
_EXTEND = f'echo $(( $(date +%s) + $1 )) > {_DEADLINE}.$$ && mv {_DEADLINE}.$$ {_DEADLINE}'
_MAIN = (f'mkdir -p {_WORKDIR} && {_EXTEND} && '
         f'while [ "$(date +%s)" -lt "$(cat {_DEADLINE})" ]; do sleep 5; done')


@dataclass(frozen=True)
class HoodyTarget:
    """Where to SSH: parsed from ``HOODY_SSH_HOST`` (``[user@]host[:port]``)."""

    host: str
    port: int = 22
    user: str = "agency"


def parse_target(raw: str) -> HoodyTarget:
    """Parse ``[user@]host[:port]``; raise ``ValueError`` when it is unusable."""
    text = (raw or "").strip()
    user = "agency"
    if "@" in text:
        user, text = text.rsplit("@", 1)
    port = 22
    if text.count(":") == 1:
        text, port_raw = text.split(":")
        port = int(port_raw)
    if not text or not user or not 0 < port < 65536:
        raise ValueError("HOODY_SSH_HOST must be [user@]host[:port]")
    return HoodyTarget(host=text, port=port, user=user)


class HoodyCommandResult:
    """E2B-shaped command result: ``stdout``, ``stderr``, ``exit_code``."""

    def __init__(self, stdout: str, stderr: str, exit_code: int) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.exit_code = exit_code


def _text(data: Any) -> str:
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data or "")


async def _ssh(conn: Any, argv: list[str], *, timeout: float | None = None,
               stdin: bytes | None = None) -> HoodyCommandResult:
    """Run *argv* on the box (each item shell-quoted) and return its result."""
    process = await conn.create_process(shlex.join(argv), encoding=None)
    if stdin:
        process.stdin.write(stdin)
    process.stdin.write_eof()  # always close stdin, so nothing on the box waits for input
    proc = await process.wait(check=False, timeout=timeout)
    code = proc.exit_status if proc.exit_status is not None else -1
    return HoodyCommandResult(_text(proc.stdout), _text(proc.stderr), int(code))


# Docker's own words when the container is gone or Docker is down. ``docker exec`` reports
# that as a failed command, which must not pass for the command's own answer.
_GONE = ("Error response from daemon:", "Error: No such container", "Cannot connect to the Docker daemon")


async def _exec(conn: Any, argv: list[str], **kwargs: Any) -> HoodyCommandResult:
    """:func:`_ssh` for ``docker exec``; raises ``ConnectionError`` when the container is gone."""
    res = await _ssh(conn, argv, **kwargs)
    if res.exit_code != 0 and res.stderr.strip().startswith(_GONE):
        raise ConnectionError(f"hoody: the sandbox is gone: {res.stderr.strip()[:200]}")
    return res


class _Commands:
    def __init__(self, conn: Any, name: str) -> None:
        self._conn, self._name = conn, name

    async def run(self, cmd: str, timeout: float | None = 60,
                  background: bool = False) -> HoodyCommandResult:
        """Run *cmd* under bash in the container. ``timeout=0`` means no limit, as on E2B."""
        if background:
            return await _exec(self._conn, ["docker", "exec", "-d", "-w", _WORKDIR,
                                            self._name, "bash", "-c", cmd], timeout=30)
        argv = ["docker", "exec", "-w", _WORKDIR, self._name]
        if timeout:
            # Kill the command in the container too: an SSH-side timeout alone left it
            # running, holding the sandbox's CPU and memory until the container went.
            argv += ["timeout", "-k", "5", str(int(timeout)), "bash", "-c", cmd]
            return await _exec(self._conn, argv, timeout=timeout + 15)
        return await _exec(self._conn, argv + ["bash", "-c", cmd], timeout=None)


class _Files:
    def __init__(self, conn: Any, name: str) -> None:
        self._conn, self._name = conn, name

    async def write(self, path: str, data: str | bytes) -> None:
        payload = data.encode("utf-8") if isinstance(data, str) else data
        script = 'mkdir -p -- "$(dirname -- "$1")" && cat > "$1"'
        res = await _exec(self._conn, ["docker", "exec", "-i", self._name, "sh", "-c",
                                       script, "sh", path], timeout=120, stdin=payload)
        if res.exit_code != 0:
            raise OSError(f"write {path} failed: {res.stderr.strip()[:200]}")

    async def read(self, path: str) -> str:
        """Return the file as text; a missing file raises ``FileNotFoundError``."""
        res = await _exec(self._conn, ["docker", "exec", self._name, "cat", "--", path],
                          timeout=120)
        if res.exit_code != 0:
            if "No such file" in res.stderr:
                raise FileNotFoundError(path)
            raise OSError(f"read {path} failed: {res.stderr.strip()[:200]}")
        return res.stdout


class HoodySandbox:
    """A Docker container on the Hoody box behind the E2B ``AsyncSandbox`` surface."""

    def __init__(self, conn: Any, name: str) -> None:
        self._conn = conn
        self.sandbox_id = name
        self.commands = _Commands(conn, name)
        self.files = _Files(conn, name)

    async def set_timeout(self, timeout_sec: int) -> None:
        """Keep the container alive for *timeout_sec* more seconds."""
        res = await _ssh(self._conn, ["docker", "exec", self.sandbox_id, "sh", "-c",
                                      _EXTEND, "sh", str(int(timeout_sec))], timeout=30)
        if res.exit_code != 0:
            raise RuntimeError(f"hoody: keepalive failed: {res.stderr.strip()[:200]}")

    def get_host(self, port: int) -> str:
        raise NotImplementedError("Hoody sandboxes have no public preview route")

    async def kill(self) -> None:
        """Remove the container; raise if it could not be removed."""
        try:
            try:
                await _remove(self._conn, [self.sandbox_id])
            except Exception as exc:  # noqa: BLE001 - removal is idempotent, so try once more
                log.warning("Hoody sandbox: removing %s failed, retrying on a new connection: %s",
                            self.sandbox_id, exc)
                self._conn.drop()
                await _remove(self._conn, [self.sandbox_id])
        except Exception as exc:
            log.warning("Hoody sandbox: %s was left to expire by itself: %s", self.sandbox_id, exc)
            raise
        finally:
            self._conn.close()


async def _remove(conn: Any, names: list[str], timeout: float = 120) -> None:
    """``docker rm -f`` *names*; raise ``RuntimeError`` unless Docker confirms it."""
    res = await _ssh(conn, ["docker", "rm", "-f", *names], timeout=timeout)
    if res.exit_code != 0:
        raise RuntimeError(f"hoody: docker rm failed: {res.stderr.strip()[:300]}")


async def reap_stale(conn: Any, now: float | None = None) -> int:
    """Remove sandbox containers older than ``_MAX_AGE_SEC``; return how many."""
    res = await _ssh(conn, ["docker", "ps", "-a", "--filter", f"label={_LABEL}",
                            "--format", '{{.Names}} {{.Label "agency.created"}}'], timeout=60)
    cutoff = (now if now is not None else time.time()) - _MAX_AGE_SEC
    stale = []
    for line in res.stdout.splitlines():
        parts = line.split()
        try:
            if len(parts) == 2 and float(parts[1]) < cutoff:
                stale.append(parts[0])
        except ValueError:
            continue
    if stale:
        await _remove(conn, stale)
        log.warning("Hoody sandbox: removed %d leaked container(s)", len(stale))
    return len(stale)


async def _free_mb(conn: Any) -> int | None:
    """Free space where Docker keeps its data, in MB; ``None`` when unknown."""
    res = await _ssh(conn, ["sh", "-c", "df -Pm /var/lib/docker 2>/dev/null || df -Pm /"], timeout=30)
    try:
        return int(res.stdout.splitlines()[1].split()[3])
    except (IndexError, ValueError):
        return None


async def make_room(conn: Any) -> None:
    """Clean the box's disk when it runs low; raise ``RuntimeError`` when that is not enough.

    Removes stopped sandboxes and image layers no image uses. Running sandboxes, other
    containers, named images, volumes and build caches are not touched.
    """
    free = await _free_mb(conn)
    if free is None or free >= _MIN_FREE_MB:
        return
    log.warning("Hoody sandbox: %d MB free on the server; cleaning up", free)
    for argv in (["docker", "container", "prune", "-f", "--filter", f"label={_LABEL}"],
                 ["docker", "image", "prune", "-f"]):
        try:
            await _ssh(conn, argv, timeout=120)
        except Exception as exc:  # noqa: BLE001 - the measurement below decides
            log.warning("Hoody sandbox: cleanup step %s failed: %s", argv[1], exc)
    free = await _free_mb(conn)
    if free is not None and free < _MIN_FREE_MB:
        raise RuntimeError(f"hoody: only {free} MB free on the server after cleaning up")


async def _connect(config: Any) -> Any:
    import asyncssh

    if not config.ssh_host_key:
        raise RuntimeError("hoody: HOODY_SSH_HOST_KEY is not set; refusing an unpinned host")
    target = parse_target(config.api_url or "")
    pattern = target.host if target.port == 22 else f"[{target.host}]:{target.port}"
    return await asyncssh.connect(
        target.host, port=target.port, username=target.user,
        client_keys=[asyncssh.import_private_key(config.api_key)],
        known_hosts=asyncssh.import_known_hosts(f"{pattern} {config.ssh_host_key}\n"),
        connect_timeout=20,
        # Agents idle for minutes on model replies; gateways drop silent connections.
        keepalive_interval=15, keepalive_count_max=3,
    )


class _Link:
    """The SSH connection of one sandbox, reopened on use if it has dropped."""

    def __init__(self, config: Any, conn: Any) -> None:
        self._config, self._conn = config, conn
        self._lock = asyncio.Lock()
        self._closed = False

    async def create_process(self, command: str, **kwargs: Any) -> Any:
        import asyncssh

        conn = self._conn
        if not conn.is_closed():
            try:
                return await conn.create_process(command, **kwargs)
            except asyncssh.ChannelOpenError as exc:
                if exc.code != asyncssh.OPEN_CONNECT_FAILED:
                    raise  # the command may have been sent; do not run it twice
                log.info("Hoody sandbox: SSH channel refused; reconnecting: %s", exc)
        async with self._lock:
            if self._closed:
                raise ConnectionError("hoody: the sandbox is closed")
            if self._conn is conn:  # else another command already reconnected
                conn.close()
                self._conn = await _connect(self._config)
                if self._closed:  # closed while connecting: nobody else will close this one
                    self._conn.close()
                    raise ConnectionError("hoody: the sandbox is closed")
        return await self._conn.create_process(command, **kwargs)

    def drop(self) -> None:
        """Close the connection; the next command opens a new one."""
        self._conn.close()

    def close(self) -> None:
        """Close for good: later commands fail instead of reconnecting."""
        self._closed = True
        self._conn.close()


async def _remove_quietly(conn: Any, name: str) -> None:
    try:
        await asyncio.shield(_remove(conn, [name], timeout=30))
    except BaseException as exc:  # noqa: BLE001 - cleanup must not mask the original error
        log.warning("Hoody sandbox: could not remove %s after a failed start: %s", name, exc)


async def _ensure_image(conn: Any, image: str) -> None:
    """Pull *image* if missing, before taking the lock: a first pull takes minutes."""
    res = await _ssh(conn, ["docker", "image", "inspect", "-f", "{{.Id}}", image], timeout=30)
    if res.exit_code == 0:
        return
    res = await _ssh(conn, ["docker", "pull", "-q", image], timeout=_START_TIMEOUT_SEC)
    if res.exit_code != 0:
        raise RuntimeError(f"hoody: docker pull failed: {res.stderr.strip()[:300]}")


async def _start(conn: Any, run: list[str], max_sandboxes: int) -> None:
    """Run the ``docker run`` in *run* once a slot is free (``0`` = no cap)."""
    if max_sandboxes <= 0:
        res = await _ssh(conn, run, timeout=_START_TIMEOUT_SEC)
    else:
        argv = ["sh", "-c", _ADMIT, "sh", str(max_sandboxes), _LABEL, *run]
        give_up = time.monotonic() + _SLOT_WAIT_SEC
        while True:
            res = await _ssh(conn, argv, timeout=_START_TIMEOUT_SEC)
            if res.exit_code != _BUSY_EXIT:
                break
            if time.monotonic() >= give_up:
                raise RuntimeError(
                    f"hoody: all {max_sandboxes} sandbox slots stayed busy for {_SLOT_WAIT_SEC}s "
                    "(HOODY_MAX_SANDBOXES)")
            await asyncio.sleep(_SLOT_POLL_SEC)
    if res.exit_code != 0:
        raise RuntimeError(f"hoody: docker run failed: {res.stderr.strip()[:300]}")


async def open_hoody_sandbox(config: Any) -> HoodySandbox:
    """Start a sandbox container on the Hoody box for *config* (provider ``hoody``)."""
    conn = _Link(config, await _connect(config))
    name = f"agency-sbx-{uuid.uuid4().hex[:12]}"
    try:
        try:
            await reap_stale(conn)
        except Exception as exc:  # noqa: BLE001 - reaping is housekeeping, not a gate
            log.warning("Hoody sandbox: stale-container sweep failed: %s", exc)
        await make_room(conn)
        image = config.template or _DEFAULT_IMAGE
        await _ensure_image(conn, image)
        await _start(conn, [
            "docker", "run", "-d", "--rm", "--name", name,
            "--label", f"{_LABEL}=1", "--label", f"agency.created={int(time.time())}",
            "--memory", f"{config.memory_mb}m", *_LIMITS, image,
            "sh", "-c", _MAIN, "sh", str(config.timeout_sec),
        ], config.max_sandboxes)
    except BaseException:
        # Docker may have created the container even though we never saw the reply
        # (cancellation, a dropped channel): remove it by name, best-effort.
        await _remove_quietly(conn, name)
        conn.close()
        raise
    sandbox = HoodySandbox(conn, name)
    try:
        # Every later exec runs in the workdir, so it must exist before first use.
        res = await _ssh(conn, ["docker", "exec", name, "mkdir", "-p", _WORKDIR], timeout=30)
        if res.exit_code != 0:
            raise RuntimeError(f"hoody: sandbox did not start: {res.stderr.strip()[:300]}")
    except BaseException:
        await _remove_quietly(conn, name)
        conn.close()
        raise
    return sandbox
