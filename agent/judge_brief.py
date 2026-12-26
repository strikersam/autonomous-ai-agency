"""agent/judge_brief.py — what the run judge is told when a run changed no files.

Production 2026-10-15: research tasks (trend scoping: "research … no code
change; surface a recommendation only") were judged by the code-review judge,
which saw "Diff: (unavailable)" and rejected every one, so no research task
could ever pass. A run that changed no files is now judged on its findings: it
passes only when the goal asked for analysis rather than a change and the
findings answer it. A goal that needed a code change still fails, as before.
"""

from __future__ import annotations

import json
from typing import Any

# tasks/verification.py sends a report back for rework when this list is not empty.
UNPROVEN_KEY = (
    "unproven (list of strings: each claim the conclusion rests on that is stated as fact but that what you were "
    "shown contradicts or does not support, and each main question of the goal that stays unanswered, for example "
    "because the data could not be read; an empty list when there is none, and no side remarks), "
)

CODE_JUDGE_SYSTEM = (
    "You are a code-review judge. Review the diff against the goal and the "
    "plan. REJECT when the diff does not accomplish the goal, removes or "
    "rewrites working code the goal did not ask to change, touches files the "
    "plan did not name, or adds URLs, names, contacts or identifiers that do "
    "not appear elsewhere in the repository. REJECT placeholder work: stub "
    "or empty files, files named after a task id, code that only exists to "
    "make an error go away, or notes and logs when the goal asks for a code "
    "change. Respond with ONLY a JSON object "
    "with keys: verdict (APPROVED, APPROVED_WITH_CONDITIONS, or REJECTED), "
    "security (PASS, WARN, or FAIL), correctness (PASS, WARN, or FAIL), "
    + UNPROVEN_KEY + "notes (string)."
)

NO_CHANGE_JUDGE_SYSTEM = (
    "You are a code-review judge. This run changed no files, so there is no diff; "
    "judge the findings instead. APPROVE only when the goal asks for research, "
    "analysis, an evaluation or a recommendation (not a code, config or docs change) "
    "AND the findings below substantively answer it with a concrete conclusion. "
    "REJECT when the goal required changing files, when the findings are empty, "
    "generic or off-topic, or when they rest on files or facts the findings do not "
    "show. Respond with ONLY a JSON object with keys: verdict (APPROVED, "
    "APPROVED_WITH_CONDITIONS, or REJECTED), security (PASS, WARN, or FAIL), "
    "correctness (PASS, WARN, or FAIL), " + UNPROVEN_KEY + "notes (string: state the recommendation "
    "the findings support)."
)

# Tools that only read. A run whose tool calls were all from this set changed
# nothing even if no step reported changed_files; any other tool (write_file,
# run_command, a commit, a subagent, an unknown registry tool) may have written,
# so that run keeps the code judge and its diff.
READ_ONLY_TOOLS: frozenset[str] = frozenset({
    "finish", "error", "read_file", "head_file", "file_index", "list_files", "search_code",
    "get_overview", "get_context", "get_risk", "get_why", "recall_memory", "git_status", "git_diff",
    "github_read_repo_file", "github_list_repos", "github_list_branches", "github_get_issue",
    "fetch_url", "web_search", "fetch_rss", "browse_page", "youtube_transcript", "read_tool_output",
    "code_trace", "code_search", "code_impact", "recommend_skills", "get_current_time", "check_delegation",
    "run_code",  # reads only; a write it proposes is recorded under that write's own tool name
    "time_budget", "stuck_detector",  # loop signals the runner records, not tool calls
})

_PER_RESULT_CHARS = 800
_FINDINGS_CHARS = 9000
_CONCLUSION_CHARS = 6000  # a finish answer is what the person reads, so the judge gets as much of it
_ANSWERS_CHARS = 24_000  # shared by all finish answers of a run
_COMMAND_CHARS = 300


def planned_a_change(plan: Any) -> bool:
    """True when the plan has an edit or create step: the goal needs files changed."""
    return any(getattr(s, "type", "") in ("edit", "create") for s in getattr(plan, "steps", None) or [])


def changed_nothing(step_results: list[dict[str, Any]], plan: Any = None) -> bool:
    """True for a research run: steps ran, none changed a file, and none was meant to.

    A plan with an edit or create step stays with the code judge, so a code
    goal whose edits were skipped or failed is never judged as research. So
    does a run that called any tool outside READ_ONLY_TOOLS: an analyze step's
    tool loop can call write_file while the step still reports no changed files.
    """
    if plan is not None and planned_a_change(plan):
        return False
    tools = {o.get("tool") for s in step_results for o in s.get("observations") or [] if isinstance(o, dict)}
    return (bool(step_results) and not any(s.get("changed_files") for s in step_results)
            and tools <= READ_ONLY_TOOLS)


def recorded_no_change(step_results: list[dict[str, Any]], plan: Any = None) -> bool:
    """True for an analysis run with no recorded change, whichever tools it called."""
    return (bool(step_results) and not (plan is not None and planned_a_change(plan))
            and not any(s.get("changed_files") for s in step_results))


def findings_for_judge(step_results: list[dict[str, Any]], plan: Any = None, diff: str | None = "") -> str:
    """The findings section of an analysis run's brief; '' for a run that changed files or meant to.

    *diff* is what changed on disk without being recorded, None when that is unknown: a shell command can
    edit files, and a check that did so was once approved unseen.
    """
    if changed_nothing(step_results, plan):
        return f"Findings (no files were changed):\n{findings(step_results)}"
    if not recorded_no_change(step_results, plan):
        return ""
    if diff is None:
        return ("It could not be checked whether this run changed files. REJECT unless the commands and findings below "
                f"show that it only looked.\nFindings:\n{findings(step_results)}")
    if diff:
        return ("This run was only meant to look, but files changed without being reported. REJECT unless the goal "
                f"asks for exactly these changes.\nDiff:\n```diff\n{diff}\n```\nFindings:\n{findings(step_results)}")
    return ("No changed file was found. If the goal asks only for a check, an evaluation or a report, "
            f"judge these findings instead of a diff:\n{findings(step_results)}")


def conclusions(step_results: list[dict[str, Any]], plan: Any = None) -> str:
    """What an analysis run found, for the person who asked: each step's closing words, else ''."""
    from packages.security.redact import redact_secrets

    if not recorded_no_change(step_results, plan):
        return ""
    parts = []
    for step in step_results:
        said = [_text(o.get("result")).strip() for o in step.get("observations") or []
                if isinstance(o, dict) and o.get("tool") == "finish"]
        if said and said[-1] and said[-1] != "done inspecting":
            # Quoted, so a heading in it does not pass for a section of the report.
            quoted = "\n".join(f"> {line}" for line in clip(redact_secrets(said[-1]), _answer_limit(step_results)).splitlines())
            parts.append(f"**{str(step.get('description') or '')[:100]}**\n\n{quoted}")
    return "\n\n".join(parts)


def judge_system(step_results: list[dict[str, Any]], plan: Any = None) -> str:
    """The judge's system prompt for this run."""
    return NO_CHANGE_JUDGE_SYSTEM if changed_nothing(step_results, plan) else CODE_JUDGE_SYSTEM


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, default=str)
    except (TypeError, ValueError):
        return str(value)


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + f" … [clipped, {len(text)} chars in total]"


def _answer_limit(step_results: list[dict[str, Any]]) -> int:
    """How much of each finish answer is shown, the same for the judge and for the person."""
    answers = sum(o.get("tool") == "finish" for s in step_results for o in s.get("observations") or []
                  if isinstance(o, dict))
    return min(_CONCLUSION_CHARS, _ANSWERS_CHARS // max(answers, 1))


def _bounded(parts: list[tuple[bool, str]]) -> str:
    """The parts in order: every answer with its step (flagged), and the newest of the rest that fit."""
    total, room, kept = sum(len(text) + 1 for _, text in parts), _FINDINGS_CHARS, []
    for is_answer, text in reversed(parts):
        if not is_answer:
            room -= len(text) + 1
        if is_answer or room >= 0:
            kept.append(text)
    dropped = len(kept) < len(parts)
    return (f"[earlier findings clipped, {total} chars in total]\n" if dropped else "") + "\n".join(reversed(kept))


def findings(step_results: list[dict[str, Any]]) -> str:
    """The run's observations, newest last, bounded so the judge prompt stays small.

    Each result is clipped with an explicit marker, so the judge never mistakes
    a clipped observation for an incomplete answer.
    """
    from packages.security.redact import redact_secrets

    parts: list[tuple[bool, str]] = []
    answer_limit = _answer_limit(step_results)
    for step in step_results:
        answered = any(isinstance(o, dict) and o.get("tool") == "finish" for o in step.get("observations") or [])
        parts.append((answered, f"Step {step.get('step_id')} ({step.get('status')}): "
                                f"{clip(str(step.get('description') or ''), 300)}"))
        for obs in step.get("observations") or []:
            if not isinstance(obs, dict):
                continue
            # Redacted before it is cut: half a key no longer looks like one.
            is_answer = obs.get("tool") == "finish"
            body = clip(redact_secrets(_text(obs.get("result"))), answer_limit if is_answer else _PER_RESULT_CHARS)
            args = obs.get("args")
            command = redact_secrets(str(args.get("cmd") or ""))[:_COMMAND_CHARS] if isinstance(args, dict) else ""
            parts.append((is_answer, f"- {obs.get('tool', '?')}{f' `{command}`' if command else ''}: {body}"))
    return _bounded(parts) or "(no findings recorded)"


def clip_content(path: str, text: str, limit: int) -> str:
    """A changed file's content for the judge, marked when it is clipped."""
    if len(text) <= limit:
        return f"--- {path} (current content; no git baseline to diff against)\n{text}"
    return (f"--- {path} (current content, first {limit} of {len(text)} chars; "
            f"the file continues past this point)\n{text[:limit]}")
