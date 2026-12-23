"""agent/step_files.py — which file a plan step changes, and how a change to it is written.

Production 2026-12-23: tasks applied most of their steps, then failed on one that could
never work. Plans named files like ``<module identified in steps 2-3>``; models answered
with ``/app/...`` paths; and a step could only rewrite a file whole, in a reply capped near
4,000 tokens, while ``CHANGELOG.md`` is 1.5 million characters. This module turns a path
into a repo-relative one, spots a name that is no path, and applies SEARCH/REPLACE edits.

Nothing here widens the workspace: every path still passes ``WorkspaceTools._resolve_path``.
"""
from __future__ import annotations

import difflib
import json
import re
from pathlib import Path
from typing import Any

from agent.tools import plan_string_edit

# Roots a model sees in logs and docs for what is, to its tools, the repo root.
_KNOWN_ROOTS = ("/home/user/repo", "/app")
_PLACEHOLDER = re.compile(r"[<>{}*?|]")
_NO_NAME = frozenset({"", ".", "tbd", "todo", "none", "n/a", "unknown", "..."})
_EDIT_HEADER = re.compile(r"FILE:\s*(?P<path>[^\r\n]+)\s*ACTION:\s*edit\b", re.S)
_EDIT_BLOCK = re.compile(
    r"^<{5,9} ?SEARCH[^\n]*\n(?P<old>.*?)^={5,9}[ \t]*\n(?P<new>.*?)^>{5,9} ?REPLACE", re.S | re.M)

SHOWN_CHARS = 24_000  # current content put in the prompt; a longer file is edited, never replaced
_SHOWN_TAIL = 4_000
CONTEXT_ITEM_CHARS = 8_000
VERIFY_CHARS = 10_000


def repo_relative(path: str, root: str | Path) -> str:
    """*path* without quoting or a known repo root; any other path is returned as it is."""
    cleaned = str(path or "").strip().strip("`'\"").strip()
    for base in (str(root).replace("\\", "/").rstrip("/"), *_KNOWN_ROOTS):
        if base and cleaned == base:
            return "."
        if base and cleaned.startswith(base + "/"):
            cleaned = cleaned[len(base) + 1:]
            break
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def is_placeholder(path: str, root: str | Path) -> bool:
    """True when a plan's "file" describes a file (``<module from step 2>``) and names none."""
    if path.lower() in _NO_NAME or path.endswith("/"):
        return True
    if not (_PLACEHOLDER.search(path) or " " in path):
        return False
    try:
        return not (Path(root) / path).exists()
    except OSError:  # characters this filesystem does not allow
        return True


def real_targets(files: list[Any], root: str | Path) -> list[str]:
    """The step's real, repo-relative files, once each."""
    paths = [repo_relative(str(f), root) for f in files]
    return list(dict.fromkeys(p for p in paths if not is_placeholder(p, root)))


def reply_path(named: str, target: str, root: str | Path) -> str:
    """The file a reply names. An absolute path ending in the target means the target."""
    path = repo_relative(named, root)
    absolute = path.startswith("/") or re.match(r"[A-Za-z]:[\\/]", path)
    return target if absolute and path.replace("\\", "/").endswith("/" + target) else path


def with_repo_path(args: Any, root: str | Path) -> Any:
    """Tool arguments whose ``path`` is repo-relative."""
    if isinstance(args, dict) and isinstance(args.get("path"), str) and args["path"].strip():
        return {**args, "path": repo_relative(args["path"], root)}
    return args


def shown_content(content: str) -> tuple[str, bool]:
    """The part of a file that goes in the prompt, and whether that is all of it."""
    if len(content) <= SHOWN_CHARS:
        return content, True
    head = content[: SHOWN_CHARS - _SHOWN_TAIL].rsplit("\n", 1)[0]
    tail = content[-_SHOWN_TAIL:].split("\n", 1)[-1]
    hidden = len(content) - len(head) - len(tail)
    return f"{head}\n[... {hidden} characters not shown ...]\n{tail}", False


def clip_context(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tool results for the prompt, each cut to a size one read of a huge file cannot exceed."""
    clipped = []
    for item in items:
        result = item.get("result")
        text = result if isinstance(result, str) else json.dumps(result, default=str)
        if len(text) > CONTEXT_ITEM_CHARS:
            item = {**item, "result": f"{text[:CONTEXT_ITEM_CHARS]}\n[... cut, {len(text)} characters in all]"}
        clipped.append(item)
    return clipped


def is_edit_reply(raw: str) -> bool:
    """True when a reply chose ``ACTION: edit``."""
    return _EDIT_HEADER.search(raw) is not None


def apply_edit_reply(raw: str, original: str) -> tuple[str, str | None, str]:
    """``(path as named, new content or None, why not)`` for an ``ACTION: edit`` reply."""
    header = _EDIT_HEADER.search(raw)
    path = header.group("path").strip() if header else ""
    blocks = list(_EDIT_BLOCK.finditer(raw, header.end() if header else 0))
    if not blocks:
        return path, None, "ACTION: edit needs at least one complete SEARCH/REPLACE block."
    content = original
    for number, block in enumerate(blocks, start=1):
        old, new = block.group("old"), block.group("new")
        if not old.strip():
            return path, None, f"Edit {number}: SEARCH is empty. Copy the lines to change from the file."
        if content.count(old) > 1:
            return path, None, f"Edit {number}: the SEARCH text appears more than once. Include more lines around it."
        updated = plan_string_edit(content, old, new)
        if updated is None:
            return path, None, f"Edit {number}: the SEARCH text is not in the file. Copy it exactly, with its indentation."
        content = updated
    if content == original:
        return path, None, "The edit changes nothing."
    return path, content, ""


def replaces_unseen_text(raw: str, original: str) -> bool:
    """True when a reply would overwrite a file the model was only shown part of."""
    whole = re.search(r"ACTION:\s*replace\b|ACTION:\s*create\b", raw)
    return bool(whole) and not shown_content(original)[1]


def verifier_view(original: str, new: str) -> str:
    """What the Verifier reads: the whole new file, or its diff when the file is too long to show."""
    if len(new) <= VERIFY_CHARS:
        return new
    diff = "\n".join(difflib.unified_diff(original.splitlines(), new.splitlines(), "before", "after", lineterm=""))
    cut = f"\n[... diff cut, {len(diff)} characters in all]" if len(diff) > VERIFY_CHARS else ""
    return f"(long file; this is the diff of the change)\n{diff[:VERIFY_CHARS]}{cut}"


def target_question(goal: str, step: dict[str, Any], observations: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Ask which files a step changes, when its plan could not name them yet."""
    seen = json.dumps(clip_context(observations[-8:]), indent=2, default=str)
    return [
        {"role": "system", "content": (
            "Name the files this step has to change, using what was found so far.\n"
            'Return ONLY JSON: {"files": ["path/from/repo/root.py"]}\n'
            "At most 3 real paths, relative to the repository root. Never a description or a placeholder.\n"
            'If nothing found so far says which file, return {"files": []}.')},
        {"role": "user", "content": f"Goal:\n{goal}\n\nStep:\n{json.dumps(step, default=str)}\n\nFound so far:\n{seen}"},
    ]


def earlier_findings(step_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the run's earlier steps did and saw, short enough to hand to the next one."""
    notes = []
    for result in step_results[-6:]:
        seen = [str(o.get("result", ""))[:1_200] for o in (result.get("observations") or [])[-3:]]
        notes.append({"step": result.get("step_id"), "description": result.get("description"),
                      "status": result.get("status"), "changed_files": result.get("changed_files") or [],
                      "found": seen})
    return notes
