"""Keep ``CHANGELOG.md`` and ``docs/changelog.md`` the same when a run changed only one of them.

Projects that mirror their changelog refuse a change to one copy, and many instructions name only
one. The whole task then failed after its real work was finished. Copying the entry over needs no
model: when both held the same versions before the run, they must hold the same ones after it.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from agent import judge_repair, pr_gate, step_effects, step_files

log = logging.getLogger("qwen-proxy")

_FIRST_VERSION = "\n## ["


def _versions(text: str) -> tuple[str, str]:
    """What stands before the first version heading, and everything from there on ('' without one)."""
    text = "\n" + text.replace("\r\n", "\n")  # so a version on the first line counts too
    head, mark, rest = text.partition(_FIRST_VERSION)
    return (head, mark + rest) if mark else (text, "")


def mirrored(before: str, after: str, other_before: str, other_now: str) -> str | None:
    """The other copy's new text, or None when the two did not match before or it needs no change."""
    old, new = _versions(before)[1], _versions(after)[1]
    head, theirs = _versions(other_now)
    if not old or not new or new == old:
        return None
    if _versions(other_before)[1] != old or theirs not in (old, new):  # *new*: copied before a resume
        return None
    text = (head + new)[1:]
    return text.replace("\n", "\r\n") if "\r\n" in other_now else text


async def _write(runner: Any, path: str, text: str) -> None:
    """Write where the run's edits live: its sandbox, or the host when that is gone."""
    from agent.mcp_client import MCPUnavailableError

    if runner._mcp is not None:
        try:
            await runner._mcp.call_tool("apply_diff", {"path": path, "new_content": text})
            return
        except MCPUnavailableError:
            log.info("The sandbox is gone; writing %s on the host", path)
    await asyncio.to_thread(runner.tools.apply_diff, path, text)


async def complete(runner: Any, steps: list[dict[str, Any]], base: str) -> str | None:
    """Give the untouched changelog the change that *steps* made to the other one.

    *base* is the commit the steps started from. The file is added to the step that changed its twin,
    so it is committed, checked and reviewed like any other. Never raises: without it the checks
    before the pull request report the difference, as before.
    """
    try:
        root = Path(runner.tools.root)
        changed = {step_files.project_path(root, f): f for f in judge_repair.changed(steps)}
        touched = [name for name in pr_gate.CHANGELOGS if name in changed]
        if len(touched) != 1 or not (root / pr_gate.PARITY_SCRIPT).is_file():
            return None
        name = touched[0]
        step = next(s for s in reversed(steps)
                    if s.get("status") == "applied" and changed[name] in step_effects.all_files(s))
        other = next(c for c in pr_gate.CHANGELOGS if c != name)
        before, other_before = [
            await asyncio.to_thread(pr_gate.text_at, root, base, path) for path in (name, other)]
        after = (await step_files.load_view(runner, name, {})).text
        now = (await step_files.load_view(runner, other, {})).text
        text = mirrored(before, after, other_before, now)
        if text is None:
            return None
        await _write(runner, other, text)
    except Exception:
        log.warning("Could not copy the changelog entry to the other changelog", exc_info=True)
        return None
    step["changed_files"] = [*(step.get("changed_files") or []), other]
    log.info("Copied the change in %s to %s", name, other)
    return other
