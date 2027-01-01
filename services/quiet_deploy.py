"""services/quiet_deploy.py — deploy a merge only when no task is running.

With ``DEPLOY_WAIT_FOR_TASKS`` on, and the host set not to deploy pushes itself, this
build decides when it is replaced. A merge makes it hold new task runs, wait for the
running ones (``DEPLOY_MAX_WAIT_MINUTES`` at most) and then call the host's deploy hook.
Merges that arrive meanwhile go out in the same deploy.

One small note in the settings store says which build followed master last, and which
commit it asked for, how often, and whether the host took the request. From it the next
build knows whether it is the result of that request, a restart, or a rollback. After a
rollback only the commit that was rolled back is left alone; any other merge is deployed.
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
        self._skip = ""  # the commit this build must not ask for
        self._target = ""  # the merge that is waiting
        self._waiting_since: float | None = None
        self._asked_at: float | None = None
        self._requests = 0
        self._forgotten = False  # the note was cleared because the switch is off
        self._tries_before = 0  # requests an earlier run of this build made for ``_target``

    @property
    def follows_master(self) -> bool:
        """True when this build was current, or is waiting to be replaced by a merge."""
        return self._started and (not self._skip or self._waiting_since is not None)

    async def check(self) -> bool:
        """One round. True when the host accepted a deploy request in it."""
        live, hook = deployed_commit(), deploy_settings.deploy_hook_url()
        if not (live and hook):
            return False
        switch = await _switch()
        if switch is None:
            return False  # a hold that is not renewed ends by itself
        if not switch:
            self._stop_waiting()
            await self._forget()
            return False
        await self._remember(live)
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            master = await _master_commit(client)
            if not master:
                return False
            if not self._started:
                await self._begin(live, master)
            if self._nothing_to_do(live, master) or not self._is_quiet(master):
                return False
            return await self._ask(client, hook, live, master)

    async def _forget(self) -> None:
        """While the switch is off others deploy, so the note would mislead a later build."""
        if self._forgotten:
            return
        try:
            if await _load():
                await _save()
            self._forgotten = True
        except Exception as exc:  # noqa: BLE001 - the repeat of dropped deploys must still run
            log.warning("Quiet deploy: the old note could not be cleared (%s); trying again later", type(exc).__name__)

    async def _remember(self, live: str) -> None:
        """Switched on again: write down what this build already found out."""
        if self._forgotten and self._started:
            await _save(live=live, **({"asked": self._skip, "accepted": True} if self._skip else {}))
        self._forgotten = False

    async def _begin(self, live: str, master: str) -> None:
        """Find out whether this build follows master or was put here by a rollback."""
        note = await _load()
        before, asked = str(note.get("live") or ""), str(note.get("asked") or "")
        if master.startswith(live):
            await _save(live=live)
        elif before == live and asked:  # the build that asked is back
            if note.get("accepted"):
                self._leave(asked, "it was deployed before and did not stay")
            elif int(note.get("tries") or 0) >= MAX_REQUESTS:
                self._leave(asked, "asking for it ended this app each time")
            elif asked == master:
                self._target, self._tries_before = master, int(note.get("tries") or 0)
        elif asked.startswith(live):  # the result of that request; master moved on during the build
            await _save(live=live)
        elif asked:  # a rollback to an older build: the one asked for never made its first check
            self._leave(asked, "this build was started after it")
        elif before != live:  # not put here by this module: a rollback, or the first start
            self._leave(before or master, "this build was started after it")
            await _save(live=live, asked=self._skip, accepted=True)  # a restart skips the same one only
        self._started = True

    def _leave(self, commit: str, why: str) -> None:
        self._skip = commit
        log.warning("Quiet deploy: %s is not deployed, %s. The next merge is; Deploy latest in the "
                    "host's console deploys it now", commit[:7], why)

    def _nothing_to_do(self, live: str, master: str) -> bool:
        if self._asked_at is not None:
            if time.monotonic() - self._asked_at < GRACE_SECONDS:
                deploy_hold.hold(HOLD_SECONDS)  # the host is building; this process ends soon
                return True
            log.error("Quiet deploy: %s did not go live after the host accepted it; tasks go on. "
                      "See the host's console (Deployments)", self._target[:7])
            self._skip, self._asked_at, self._waiting_since = self._target, None, None
        if master.startswith(live) or (self._skip and master.startswith(self._skip)):
            self._stop_waiting()
            return True
        return False

    def _is_quiet(self, master: str) -> bool:
        """Hold new runs; True when the running ones are done or had their time."""
        now = time.monotonic()
        if self._waiting_since is None or not deploy_hold.active():
            # Also after an outage that outlasted the hold: runs started since get their time.
            self._waiting_since = now
            log.info("Quiet deploy: %s waits for the running tasks; no new ones start", master[:7])
        deploy_hold.hold(HOLD_SECONDS)
        if master != self._target:
            self._target, self._requests, self._tries_before = master, 0, 0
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
        self._requests += 1
        tries = self._tries_before + self._requests
        accepted = False
        try:
            # Saved first: this process can end as soon as the host has the request.
            await _save(live=live, asked=master, tries=tries)
            accepted = await _call_hook(client, hook, master[:7], first=True)
            if accepted:
                self._asked_at, self._skip = time.monotonic(), ""
                await _save(live=live, asked=master, tries=tries, accepted=True)
        except Exception as exc:  # noqa: BLE001 - counted below, so the tasks never wait for ever
            log.warning("Quiet deploy: the note about %s could not be saved (%s)",
                        master[:7], type(exc).__name__)
        if not accepted and tries >= MAX_REQUESTS:
            log.error("Quiet deploy: gave up on %s after %d requests; start it in the host's "
                      "console (Deploy latest)", master[:7], MAX_REQUESTS)
            self._skip = master
            self._stop_waiting()
        return accepted

    def _stop_waiting(self) -> None:
        self._waiting_since, self._requests = None, 0
        deploy_hold.release()


async def _switch() -> bool | None:
    """The saved switch; None when it cannot be read, so that nothing is done on a guess."""
    try:
        saved = await control_overrides.read_overrides()
    except Exception as exc:  # noqa: BLE001 - a storage error must not deploy
        log.warning("Quiet deploy: the saved switch could not be read (%s); asking later",
                    type(exc).__name__)
        return None
    return deploy_settings.waits_for_tasks(saved.get("DEPLOY_WAIT_FOR_TASKS"))


async def _load() -> dict[str, Any]:
    from db import get_store

    doc = await get_store().app_settings.find_one({"key": STATE_KEY})
    value = doc.get("value") if isinstance(doc, dict) else None
    return value if isinstance(value, dict) else {}


async def _save(**note: Any) -> None:
    """Replace the whole note: ``live``, and after a request ``asked``, ``tries``, ``accepted``."""
    from db import get_store

    await get_store().app_settings.update_one(
        {"key": STATE_KEY},
        {"$set": {"key": STATE_KEY, "value": note, "updated_at": time.time()}},
        upsert=True)
