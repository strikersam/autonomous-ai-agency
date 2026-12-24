"""A task's sandbox is gone or full: stop the run, keep its progress, go on in a new one."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

log = logging.getLogger("qwen-proxy")

BUSY = "slots stayed busy"  # said by services/hoody_sandbox.py: waiting is normal then
NO_SPACE = "No space left on device"
MIN_FREE_KB = 200 * 1024
_PROBE_WAITS_S = (0.0, 2.0, 5.0)


class SandboxLost(BaseException):
    """No sandbox to work in.

    Not an ``Exception``, like ``CancelledError``: the agent loop turns every ``Exception``
    from a tool into an answer for the model or a retry on the app's own server, and both are
    wrong once the sandbox with all the edits is gone. Only the runtime adapters catch it.
    """

    progress: Any = None  # the run's RunResume, set by the adapter


def sandbox_required() -> bool:
    """True when tasks must run in a sandbox: one is set up and the control is on."""
    from packages.config.sandbox_settings import tasks_only_in_sandbox
    from services.e2b_config import e2b_enabled

    return tasks_only_in_sandbox() and e2b_enabled()


# With a sandbox required, only these may run a task: the others start a program on the app's
# own server, and ``e2b`` saves no steps to go on from.
OFF_THIS_SERVER = frozenset({"internal_agent", "hermes", "openhands"})


def may_run_tasks(runtime_id: str) -> bool:
    """Whether *runtime_id* may take a task now, given where its commands would run."""
    return runtime_id in OFF_THIS_SERVER or not sandbox_required()


async def _answers(sandbox: Any) -> bool:
    """Whether the sandbox still runs commands; a short network drop gets three tries."""
    for wait in _PROBE_WAITS_S:
        await asyncio.sleep(wait)
        try:
            result = await sandbox.commands.run("true", timeout=15)
            if (getattr(result, "exit_code", 0) or 0) == 0:
                return True
        except Exception as exc:  # noqa: BLE001 - no answer is what we are looking for
            log.info("Sandbox did not answer: %s", exc)
    return False


async def is_full(sandbox: Any, workdir: str) -> bool:
    """Whether the disk under *workdir* is really full; output alone can quote the message."""
    try:
        result = await sandbox.commands.run(f"df -Pk {workdir} | awk 'NR==2 {{print $4}}'", timeout=15)
        return int(str(result.stdout).strip()) < MIN_FREE_KB
    except Exception:  # noqa: BLE001 - unknown is not full
        return False


async def reason_lost(sandbox: Any, workdir: str, error: BaseException) -> str | None:
    """Why the run cannot go on in *sandbox* after *error*, or ``None`` when it can."""
    if not await _answers(sandbox):
        return f"the sandbox stopped answering ({str(error)[:200]})"
    if NO_SPACE in str(error) and await is_full(sandbox, workdir):
        return "the sandbox server's disk is full"
    return None


def why_doubtful(raw: str) -> str:
    """Why a ``run_command`` answer may come from a lost sandbox (disk full, killed with it), or ``""``."""
    try:
        code = json.loads(raw).get("exit_code")
    except (ValueError, AttributeError):
        return ""
    if code and NO_SPACE in raw:
        return NO_SPACE
    return "a command was killed" if code == 137 else ""


def not_finished(error: BaseException) -> str:
    """A ``run_command`` answer for a command that gave no result in a working sandbox."""
    return json.dumps({"stdout": "", "exit_code": 124, "stderr":
                       f"The command gave no result ({type(error).__name__}: {str(error)[:300]}). "
                       "It may have run too long."})


def health() -> tuple[str, str]:
    """``(pass|warn, detail)`` for the Doctor: where task commands run."""
    from packages.config.sandbox_settings import tasks_only_in_sandbox
    from services.e2b_config import e2b_enabled, sandbox_providers

    if not e2b_enabled():
        return "warn", "No sandbox server is set up: agents run commands on this server and use its disk."
    names = ", ".join(sandbox_providers())
    if not tasks_only_in_sandbox():
        return "warn", f"Tasks use {names}, but run on this server when that fails (TASKS_ONLY_IN_SANDBOX is off)."
    return "pass", (f"Agents work only on: {names}. The last checks before a pull request "
                    "(compile and the change's tests) still run on this server.")
