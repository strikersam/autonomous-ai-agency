"""services/quiet_deploy.py — deploy a merge only when no task is running.

With ``DEPLOY_WAIT_FOR_TASKS`` on, and the host set not to deploy pushes itself, this
build decides when it is replaced. A merge makes it hold new task runs, wait for the
running ones (``DEPLOY_MAX_WAIT_MINUTES`` at most) and then call the host's deploy hook.
Merges that arrive meanwhile go out in the same deploy.

One small document remembers which build was following master and which commit it asked
for. So the next build knows whether it is the result of that request, in which case a
merge that landed during the build is deployed too, or a rollback, in which case the
commit that was rolled back is left alone until a newer one arrives.
"""
from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from packages.config import control_overrides, deploy_settings
from services.deploy_catchup import GRACE_SECONDS, MAX_REQUESTS, _call_hook, _master_commit
from tasks import deploy_hold
from version import deployed_commit

log = logging.getLogger("qwen-proxy")

STATE_KEY = "deploy_follow"
# Longer than the pause between two checks, so the hold never lapses in between.
HOLD_SECONDS = 300


class QuietDeploy:
    """Follows master and replaces this build when its task runs are done."""

    def __init__(self) -> None:
        self._started = False
        self._skip = ""  # a commit this build must not ask for
        self._waiting_since: float | None = None
        self._asked_at: float | None = None
        self._asked = ""
        self._requests = 0

    async def check(self) -> bool:
        """One round. True when the host accepted a deploy request in it."""
        live, hook = deployed_commit(), deploy_settings.deploy_hook_url()
        if not (live and hook and await _switch_is_on()):
            self._stop_waiting()
            return False
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            master = await _master_commit(client)
            if not master:
                return False  # a hold that is not renewed ends by itself
            if not self._started:
                await self._begin(live, master)
            if self._nothing_to_do(live, master) or not self._is_quiet(master):
                return False
            return await self._ask(client, hook, live, master)

    async def _begin(self, live: str, master: str) -> None:
        """Find out whether this build follows master or was put here by a rollback."""
        saved = await _load()
        current = master.startswith(live)
        if saved.get("asked") == master and not current:
            self._skip = master  # it was deployed and did not stay
        elif current or saved.get("live") == live or saved.get("asked"):
            await _save(live, "")
        else:
            self._skip = master
        self._started = True

    def _nothing_to_do(self, live: str, master: str) -> bool:
        if self._asked_at is not None:
            if time.monotonic() - self._asked_at < GRACE_SECONDS:
                deploy_hold.hold(HOLD_SECONDS)  # the host is building; this process ends soon
                return True
            log.error("Quiet deploy: %s did not go live after the host accepted it; tasks go on. "
                      "See the host's console (Deployments)", self._asked[:7])
            self._skip, self._asked_at, self._waiting_since = self._asked, None, None
        if master.startswith(live) or master == self._skip:
            self._stop_waiting()
            return True
        return False

    def _is_quiet(self, master: str) -> bool:
        """Hold new runs; True when the running ones are done or had their time."""
        deploy_hold.hold(HOLD_SECONDS)
        now = time.monotonic()
        if self._waiting_since is None:
            self._waiting_since = now
            log.info("Quiet deploy: %s waits for the running tasks; no new ones start", master[:7])
        running = deploy_hold.running()
        if not running:
            return True
        limit = deploy_settings.deploy_max_wait_minutes()
        if now - self._waiting_since < limit * 60:
            return False
        log.warning("Quiet deploy: %d task(s) still run after %d minutes; deploying %s. They go on "
                    "from their last finished step", len(running), limit, master[:7])
        return True

    async def _ask(self, client: httpx.AsyncClient, hook: str, live: str, master: str) -> bool:
        # Saved first: this process can end as soon as the host has the request.
        await _save(live, master)
        self._requests += 1
        if await _call_hook(client, hook, master[:7], "is ready to go live"):
            self._asked, self._asked_at, self._requests = master, time.monotonic(), 0
            return True
        await _save(live, "")
        if self._requests >= MAX_REQUESTS:
            log.error("Quiet deploy: gave up on %s after %d requests; start it in the host's "
                      "console (Deploy latest)", master[:7], MAX_REQUESTS)
            self._skip = master
            self._stop_waiting()
        return False

    def _stop_waiting(self) -> None:
        self._waiting_since, self._requests = None, 0
        deploy_hold.release()


async def _switch_is_on() -> bool:
    """The saved switch. Unreadable counts as off: nothing is deployed on a guess."""
    try:
        saved = await control_overrides.read_overrides()
    except Exception as exc:  # noqa: BLE001 - a storage error must not deploy
        log.warning("Quiet deploy: the saved switch could not be read (%s); asking later",
                    type(exc).__name__)
        return False
    return deploy_settings.waits_for_tasks(saved.get("DEPLOY_WAIT_FOR_TASKS"))


async def _load() -> dict[str, Any]:
    from db import get_store

    doc = await get_store().app_settings.find_one({"key": STATE_KEY})
    value = doc.get("value") if isinstance(doc, dict) else None
    return value if isinstance(value, dict) else {}


async def _save(live: str, asked: str) -> None:
    from db import get_store

    await get_store().app_settings.update_one(
        {"key": STATE_KEY},
        {"$set": {"key": STATE_KEY, "value": {"live": live, "asked": asked}, "updated_at": time.time()}},
        upsert=True)
