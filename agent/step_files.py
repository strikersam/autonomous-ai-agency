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

# Roots a model sees in logs and docs for what is, to its tools, the repo root.
_KNOWN_ROOTS = ("/home/user/repo", "/app")
_PLACEHOLDER = re.compile(r"[<>{}*?|]")
_NO_NAME = frozenset({"", ".", "tbd", "todo", "none", "n/a", "unknown", "..."})
_HEADER = re.compile(r"FILE:\s*(?P<path>[^\r\n]+)\s*ACTION:\s*(?P<action>[a-z]+)\b")
# A file named between edit blocks: a FILE label in any style, or a path in a heading.
_FILE_LABEL = re.compile(r"^\W*FILE\W*:(?P<path>.*)$", re.I)
_HEADING = re.compile(r"^\s*#{1,6}\s")
_PATH_IN_TEXT = re.compile(r"[\w./-]*\w\.\w+|[\w.-]+/[\w./-]+")
_SEARCH = re.compile(r"<{5,9} ?SEARCH\s*$")
_DIVIDER = re.compile(r"={5,9}\s*$")
_REPLACE = re.compile(r">{5,9} ?REPLACE\s*$")
_LOOKS_LIKE_EDIT = re.compile(r"<{5,9} ?SEARCH|>{5,9} ?REPLACE|ACTION\W{1,6}edit\b", re.I)

SHOWN_CHARS = 24_000  # current content put in the prompt; a longer file is edited, never replaced
_SHOWN_TAIL = 4_000
CONTEXT_ITEM_CHARS = 8_000
VERIFY_CHARS = 10_000
DIFF_CHARS = 40_000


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


def reply_header(raw: str) -> re.Match[str] | None:
    """The reply's first FILE/ACTION pair: the one place its path and action are read from."""
    return _HEADER.search(raw)


def is_edit_reply(raw: str) -> bool:
    """True when a reply chose ``ACTION: edit``."""
    header = reply_header(raw)
    return header is not None and header.group("action") == "edit"


def looks_like_edit(raw: str) -> bool:
    """True for an edit in the wrong format, which must never be redone as a whole file."""
    return _LOOKS_LIKE_EDIT.search(raw) is not None


def _edit_blocks(text: str) -> tuple[list[tuple[list[str], list[str]]] | None, str]:
    """The reply's (old lines, new lines) pairs, and the text around them.

    The pairs are None when a marker is missing or extra.
    """
    blocks: list[tuple[list[str], list[str]]] = []
    around: list[str] = []
    state, old, new = "outside", [], []
    for line in text.replace("\r\n", "\n").split("\n"):
        if _SEARCH.match(line):
            if state != "outside":
                return None, ""
            state, old, new = "old", [], []
        elif _DIVIDER.match(line):
            if state != "old":
                return None, ""
            state = "new"
        elif _REPLACE.match(line):
            if state != "new":
                return None, ""
            blocks.append((old, new))
            state = "outside"
        elif state != "outside":
            (old if state == "old" else new).append(line)
        else:
            around.append(line)
    return (blocks if state == "outside" else None), "\n".join(around)


def _replace_lines(lines: list[str], old: list[str], new: list[str]) -> tuple[list[str] | None, str]:
    """*lines* with the one run of whole lines equal to *old* replaced, or why it cannot be.

    Trailing whitespace is ignored when comparing, and each line ending is kept.
    """
    wanted = [line.rstrip() for line in old]
    bare = [line.rstrip() for line in lines]
    size = len(wanted)
    found = [i for i in range(len(bare) - size + 1) if bare[i:i + size] == wanted]
    if not found:
        return None, "the SEARCH lines are not in the file. Copy whole lines exactly, with their indentation."
    if len(found) > 1:
        return None, "the SEARCH lines appear more than once. Include more lines around them."
    start, end = found[0], found[0] + size
    ending = "\r" if lines[start].endswith("\r") else ""
    put = [line + ending for line in new]
    if put and ending and not lines[end - 1].endswith("\r"):
        put[-1] = new[-1]  # the file's last line, which has no line ending
    return lines[:start] + put + lines[end:], ""


def _names_another_file(around: str, path: str) -> bool:
    """True when the text between edit blocks names a file other than *path*; repeating it is fine."""
    for line in around.split("\n"):
        label = _FILE_LABEL.match(line)
        if label:
            named = [label.group("path").strip(" \t\r*_`'\"")]
        else:
            named = _PATH_IN_TEXT.findall(line) if _HEADING.match(line) else []
        if any(name != path.strip("*_`'\"") for name in named):
            return True
    return False


def apply_edit_reply(raw: str, original: str) -> tuple[str, str | None, str]:
    """``(path as named, new content or None, why not)`` for an ``ACTION: edit`` reply.

    All or nothing: one block that is incomplete, missing or ambiguous refuses the reply.
    """
    header = reply_header(raw)
    path = header.group("path").strip() if header else ""
    blocks, around = _edit_blocks(raw[header.end():] if header else raw)
    if _names_another_file(around, path):
        return path, None, "Your reply names more than one file. Return the edits for the target file only."
    if blocks is None:
        return path, None, (
            "The SEARCH/REPLACE markers do not pair up: a block is cut off, or the text itself has a line "
            "of =======. Send complete blocks, and pick lines without such a line.")
    if not blocks:
        return path, None, "ACTION: edit needs at least one complete SEARCH/REPLACE block."
    lines = original.split("\n")
    for number, (old, new) in enumerate(blocks, start=1):
        if not any(line.strip() for line in old):
            return path, None, f"Edit {number}: SEARCH is empty. Copy the lines to change from the file."
        updated, why_not = _replace_lines(lines, old, new)
        if updated is None:
            return path, None, f"Edit {number}: {why_not}"
        lines = updated
    content = "\n".join(lines)
    return (path, None, "The edit changes nothing.") if content == original else (path, content, "")


def named_path(raw: str, target: str, root: str | Path) -> str:
    """The file a reply is about: the one it names, else the target."""
    match = reply_header(raw)
    return (reply_path(match.group("path"), target, root) if match else "") or target


def replaces_unseen_text(raw: str, original: str) -> bool:
    """True when a reply would overwrite a file the model was only shown part of."""
    whole = re.search(r"ACTION:\s*replace\b|ACTION:\s*create\b", raw)
    return bool(whole) and not shown_content(original)[1]


def verifier_view(original: str, new: str) -> str:
    """What the Verifier reads: the whole new file, or its diff when the file is too long to show."""
    if len(new) <= VERIFY_CHARS:
        return new
    return f"(long file; this is the diff of the change)\n{_diff(original, new)[:DIFF_CHARS]}"


def _diff(original: str, new: str) -> str:
    return "\n".join(difflib.unified_diff(original.splitlines(), new.splitlines(), "before", "after", lineterm=""))


def unchecked_change(original: str, new: str) -> list[str]:
    """An issue when the change is too large for the Verifier to see all of it."""
    if len(new) <= VERIFY_CHARS or len(_diff(original, new)) <= DIFF_CHARS:
        return []
    return ["This change is too large to review in one go. Make smaller edits with ACTION: edit."]


def target_question(goal: str, step: dict[str, Any], observations: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Ask which files a step changes, when its plan could not name them yet."""
    seen = json.dumps(clip_context(observations[-8:]), indent=2, default=str)
    return [
        {"role": "system", "content": (
            "Name the files this step has to change, using what was found so far.\n"
            'Return ONLY JSON: {"files": ["path/from/repo/root.py"]}\n'
            "At most 3 real paths, relative to the repository root. Never a description or a placeholder.\n"
            "A new file is fine when the step creates one.\n"
            "Include a file this step has already changed, if it was the right one.\n"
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
