"""Do not repeat an agent tool call that a resumed run already committed.

The agent loop calls :func:`run_recorded` for each tool call that is not a read.
With ``AGENT_REPLAY_GUARD_ENABLED`` on and a task-bound run, the call is recorded in
the run's ledger (``packages/runs/side_effects.recorded_effect``). An earlier attempt's
committed call with the same arguments is skipped on replay, and its stored result is
returned in place of running it again.

Only a call that succeeded is committed. A failed one is marked failed, so a resume
runs it again. The ledger matches replayed calls by how many times they committed,
which cannot tell a failed attempt from a committed one in a replay. So a call whose
arguments already failed in this run is never guarded (it runs as it would with the
guard off), and so is one with a longer timeout than the ledger can hold. Without a
bound run, or with the guard off, this is a plain pass through.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable

log = logging.getLogger("qwen-proxy")

_OP_TIMEOUT_S = 120.0
_TIMEOUT_MARGIN_S = 30.0
# Largest result kept in the ledger; a bigger one is not committed, so it is never skipped.
_MAX_RESULT_CHARS = 20_000

_FAILURE_WORDS = ("error", "refused", "denied", "blocked", "not applied", "not available", "governance")
# Failure strings that do not start with "[" (exact, so a successful result is never matched).
_FAILURE_STRINGS = frozenset({"(memory not available)"})


class _CallFailed(Exception):
    """Carries a tool result out of the ledger record so the call is marked failed, not committed."""

    def __init__(self, result: Any) -> None:
        super().__init__("tool call not committed")
        self.result = result


def _failed(result: Any) -> bool:
    """Err on the side of failed: a call wrongly marked failed just runs again on a resume."""
    if isinstance(result, str):
        if result.strip() in _FAILURE_STRINGS:
            return True
        head = result[:100].lower()
        return head.startswith("[") and any(word in head for word in _FAILURE_WORDS)
    return isinstance(result, dict) and bool(result.get("error"))


def is_side_effecting(tool: str) -> bool:
    """True for a tool that is neither read-only nor one of the loop's control markers."""
    from agent.checkpoint import side_effecting_calls

    return bool(side_effecting_calls([{"tool": tool}]))


def _stored(result: Any) -> str | None:
    """The result as JSON for the ledger, or None when it cannot be kept in full."""
    try:
        text = json.dumps(result)
    except (TypeError, ValueError):
        return None
    return text if len(text) <= _MAX_RESULT_CHARS else None


def _restored(ref: str | None, tool: str) -> Any:
    """The result an earlier attempt stored, with its original type."""
    if ref:
        try:
            return json.loads(ref)
        except ValueError:
            pass
    return f"[{tool} skipped: this exact call already completed in an earlier attempt]"


def _op_timeout(args: dict[str, Any]) -> float:
    asked = args.get("timeout")
    if isinstance(asked, (int, float)) and not isinstance(asked, bool) and asked > 0:
        return max(_OP_TIMEOUT_S, float(asked) + _TIMEOUT_MARGIN_S)
    return _OP_TIMEOUT_S


async def _unguarded(tool: str, args: dict[str, Any], op_timeout: float) -> bool:
    """True when the ledger cannot match this call safely, so it runs as it would with the guard off."""
    from agent.action_hash import action_hash
    from packages.config import runs_settings
    from packages.runs import side_effects
    from packages.runs.models import OperationState
    from packages.runs.operations import OperationLedger

    binding = side_effects._bound_run()
    if binding is None:
        return True
    if op_timeout > 0.9 * float(runs_settings.lease_ttl_s()):
        return True
    digest = action_hash(tool, args)
    ops = await OperationLedger(binding.store).list(binding.run_id)
    return any(op.action_hash == digest and op.state is OperationState.FAILED for op in ops)


async def run_recorded(
    run_tool: Callable[..., Awaitable[Any]], tool: str, args: dict[str, Any], **kwargs: Any,
) -> Any:
    """Run ``run_tool(tool, args, **kwargs)``, recorded in the run ledger when that applies."""
    from packages.config import runs_settings

    if not runs_settings.replay_guard_enabled() or not is_side_effecting(tool):
        return await run_tool(tool, args, **kwargs)
    from agent.action_hash import action_hash
    from packages.runs import side_effects

    try:
        action_hash(tool, args)
    except (TypeError, ValueError):
        return await run_tool(tool, args, **kwargs)  # not JSON: cannot be keyed, so not guarded
    op_timeout = _op_timeout(args)
    if await _unguarded(tool, args, op_timeout):
        return await run_tool(tool, args, **kwargs)
    try:
        async with side_effects.recorded_effect(tool, args, {"tool": tool}, op_timeout) as fx:
            if fx.skipped:
                return _restored(fx.result_ref, tool)
            result = await run_tool(tool, args, **kwargs)
            kept = None if _failed(result) else _stored(result)
            if kept is None:
                raise _CallFailed(result)
            fx.result_ref = kept
            return result
    except _CallFailed as exc:
        return exc.result
    except TimeoutError:
        return f"[tool error: {tool} timed out after {op_timeout:.0f}s]"
