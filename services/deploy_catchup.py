"""services/deploy_catchup.py — ask the host again when it dropped a merge.

Altare deploys every push to master, but now and then drops one without a trace, and the
old build keeps running. ``deploy-backend.yml`` notices, but Altare's bot protection
refuses many GitHub runners, so its call to the deploy hook often never arrives. The old
build is alive on Altare itself, where the call does get through, so it asks from here.

It acts only on a commit that master received while this process was running. A process
that started behind master may be a rollback, and must not be undone.
"""
from __future__ import annotations

import asyncio
import logging
import time

import httpx

from packages.config import control_overrides, deploy_settings, settings
from tasks import deploy_hold
from version import deployed_commit

log = logging.getLogger("qwen-proxy")

# The hook's address is its password. httpx logs every request address at INFO, and
# httpcore every answer header at DEBUG, where a redirect can repeat it.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

CHECK_SECONDS = 120
WAIT_SECONDS = 60  # while new tasks are held back, every minute counts
# A normal deploy is live in 1 to 3 minutes. The GitHub check asks after 6 to 7, so this
# leaves a deploy it started the time to replace this process.
GRACE_SECONDS = 600
MAX_REQUESTS = 3


class DeployCatchup:
    """Compares this build with master and calls the deploy hook for a dropped merge."""

    def __init__(self) -> None:
        self._was_current = False
        self._missing = ""
        self._since = 0.0
        self._requests = 0
        self._accepted = False

    async def check(self) -> bool:
        """One round. True when the hook accepted a request in it."""
        live, hook = deployed_commit(), deploy_settings.deploy_hook_url()
        if not (live and hook and deploy_settings.deploy_catchup_enabled()):
            return False
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            master = await _master_commit(client)
            if not master or not self._is_due(live, master) or not await _switch_is_on():
                return False
            self._requests += 1
            self._accepted = await _call_hook(client, hook, master[:7])
        if not self._accepted and self._requests >= MAX_REQUESTS:
            log.error("Deploy catch-up: gave up on %s after %d requests; start it in the "
                      "host's console (Deploy latest)", master[:7], MAX_REQUESTS)
        return self._accepted

    def take_over(self) -> None:
        """This build followed master until now (``services/quiet_deploy.py``)."""
        self._was_current = True

    def _is_due(self, live: str, master: str) -> bool:
        """True when ``master`` arrived while this build ran and is overdue."""
        if master.startswith(live):
            self._was_current, self._missing = True, ""
            return False
        if not self._was_current:
            return False
        if master != self._missing:
            self._missing, self._since = master, time.monotonic()
            self._requests, self._accepted = 0, False
        overdue = time.monotonic() - self._since >= GRACE_SECONDS
        return overdue and not self._accepted and self._requests < MAX_REQUESTS


async def _switch_is_on() -> bool:
    """The saved switch, read again before a deploy.

    A process that could not read the dashboard's choices at startup runs on the
    defaults, so without this it could ignore a saved "off".
    """
    try:
        saved = await control_overrides.read_overrides()
    except Exception as exc:  # noqa: BLE001 - unknown means do not deploy
        log.warning("Deploy catch-up: the saved switch could not be read (%s); asking later",
                    type(exc).__name__)
        return False
    return deploy_settings.is_on(saved.get("DEPLOY_CATCHUP_ENABLED"))


async def _master_commit(client: httpx.AsyncClient) -> str:
    """The newest commit on master, or empty when GitHub does not say."""
    headers = {"Accept": "application/vnd.github.sha"}
    if settings.gh_pat:
        headers["Authorization"] = f"Bearer {settings.gh_pat}"
    url = f"https://api.github.com/repos/{settings.github_repository}/commits/master"
    try:
        answer = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        log.warning("Deploy catch-up: GitHub did not answer (%s)", type(exc).__name__)
        return ""
    sha = answer.text.strip()
    if answer.status_code != 200 or len(sha) != 40:
        log.warning("Deploy catch-up: GitHub did not name master's commit (HTTP %s)", answer.status_code)
        return ""
    return sha


async def _call_hook(client: httpx.AsyncClient, hook: str, short: str, *, first: bool = False) -> bool:
    """Ask for a deploy. Logs the outcome, never the address."""
    why = "is ready to go live" if first else "was not deployed"
    try:
        answer = await client.post(hook)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        log.warning("Deploy catch-up: %s %s; the hook did not answer (%s)",
                    short, why, type(exc).__name__)
        return False
    if answer.is_success:
        log.warning("Deploy catch-up: %s %s; asked the host%s", short, why, "" if first else " again")
        return True
    log.warning("Deploy catch-up: %s %s; the host refused the request (HTTP %s)",
                short, why, answer.status_code)
    return False


async def deploy_catchup_loop() -> None:
    """Check forever. Switches and hook are read every round, so all are live.

    With ``DEPLOY_WAIT_FOR_TASKS`` on, ``services/quiet_deploy.py`` asks for every merge
    itself, once no task runs; repeating it after ten minutes would cut those tasks off.
    """
    from services.quiet_deploy import QuietDeploy

    catchup, quiet = DeployCatchup(), QuietDeploy()
    while True:
        try:
            if deploy_settings.waits_for_tasks():
                await quiet.check()
                if quiet.follows_master:
                    catchup.take_over()  # so a merge that waits is not lost when this is switched off
            else:
                deploy_hold.release()  # switched off while a merge was waiting
                await quiet.check()  # clears its note; reads the saved switch itself
                await catchup.check()
        except Exception as exc:  # noqa: BLE001 - the loop must outlive its errors
            # The type only: a message could quote the hook's address.
            log.warning("Deploy catch-up failed (%s); it runs again later", type(exc).__name__)
        await asyncio.sleep(WAIT_SECONDS if deploy_hold.active() else CHECK_SECONDS)
