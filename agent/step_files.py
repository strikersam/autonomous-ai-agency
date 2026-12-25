"""agent/step_files.py — how one plan step reads, names and rewrites project files.

Helpers for ``AgentRunner._execute_step``. Production 2026-12-23: most steps failed
although the model's edit was fine, because the write prompt never showed the file,
wanted it back whole, refused ``/app/x.py`` without a retry, and ran on placeholder
names such as ``tests/test_<module>.py``.

* ``project_path``: a container path (``/app/x.py``) as the workspace-relative name.
  It only rewrites text; ``WorkspaceTools`` still decides what may be opened.
* ``reject_placeholders`` / ``choose_targets``: made-up names leave the plan, and the
  executor picks real files once it has looked around.
* ``load_view`` / ``parse_answer`` / ``apply_answer``: show the current file, read the
  model's answer (search/replace edits or a whole file), and build the new content.
"""
from __future__ import annotations

import logging
import os
import posixpath
import re
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("qwen-proxy")

# Where this project lives inside its own images and inside every sandbox.
_CONTAINER_ROOTS = ("/app", "/home/user/repo")
# Tools whose ``path`` is a workspace path. Others (github_*, container tools) name other places.
PATH_TOOLS = frozenset({"read_file", "head_file", "file_index", "list_files"})

_PLACEHOLDER = re.compile(
    r"[<>*]|(?<!\{)\{[^{}]*\}(?!\})|(^|/)\.{3}(/|$)|\bpath/to/"
    r"|\b(identified|chosen|selected|determined|found) in\b|\bto be determined\b|^(tbd|unknown|n/a|none)$",
    re.I,
)
MAX_SHOWN_CHARS = 60_000
_HEAD_CHARS = 12_000
_EXCERPT_CHARS = 40_000
_WINDOW_LINES = 40
_MAX_TARGETS = 3
_EARLIER_STEPS = 6
_FINDING_CHARS = 1_200


def project_path(root: str | os.PathLike[str], path: Any) -> str:
    """*path* relative to the workspace when it names a file under a known container root."""
    text = str(path if path is not None else "").strip()
    clean = posixpath.normpath(text) if text else ""
    for own in {os.fspath(root).replace("\\", "/"), os.path.realpath(root).replace("\\", "/")}:
        if own.strip("/") and clean.startswith(own.rstrip("/") + "/"):
            return clean[len(own.rstrip("/")) + 1:]  # the same file, as tool output may spell it
    for base in _CONTAINER_ROOTS:
        if clean != base and not clean.startswith(base + "/"):
            continue
        real_root = os.path.realpath(root)
        if os.path.realpath(clean).startswith(real_root + os.sep) or os.path.realpath(clean) == real_root:
            return text  # the workspace really is there: already a valid path
        return clean[len(base) + 1:] or "."
    # One spelling per file: "./app.py" and "app.py" are the same edit history.
    return text if not text or text.startswith("/") or text.endswith("/") else clean


def with_project_path(root: str | os.PathLike[str], args: dict[str, Any]) -> dict[str, Any]:
    """*args* with its ``path`` passed through :func:`project_path`."""
    if not isinstance(args.get("path"), str):
        return args
    return {**args, "path": project_path(root, args["path"])}


def is_placeholder(name: str) -> bool:
    """True for a name no real file has: a template, a glob, a folder or a sentence."""
    text = str(name).strip()
    return not text or text.endswith("/") or bool(_PLACEHOLDER.search(text))


def reject_placeholders(plan: Any) -> Any:
    """Move made-up names out of each writing step's ``files`` into ``file_hints``.

    A non-empty ``file_hints`` is what tells the executor to choose real files itself.
    """
    for step in plan.steps:
        if step.type not in ("edit", "create"):
            continue
        if not step.files and not step.file_hints:
            step.file_hints = [step.description]  # "unknown yet", as the planning prompt asks for it
        invented = [f for f in step.files if is_placeholder(f)]
        if invented:
            log.info("Plan step %s named no real file for %s; the executor will choose", step.id, invented)
            step.files = [f for f in step.files if f not in invented]
            step.file_hints = list(dict.fromkeys([*step.file_hints, *invented]))
    return plan


def split_targets(root: str | os.PathLike[str], step: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The step's real files and its hints (a plan saved by an older version may mix them)."""
    names = [str(f) for f in step.get("files") or []]
    hints = [str(h) for h in step.get("file_hints") or []]
    if step.get("type") not in ("edit", "create"):
        return names, hints
    real: list[str] = []
    for name in names:
        path = project_path(root, name)
        (hints if _not_a_file(root, path) else real).append(path)
    return list(dict.fromkeys(real)), list(dict.fromkeys(hints))


def files_left_open(step_results: list[dict[str, Any]], planned: list[str]) -> list[str]:
    """For the judge: changed files the executor was asked to pick, which are no plan violation.

    The planner may leave a step's files empty; the judge then rejected the fixed file itself as
    "not named in the planned files" (production 2026-12-24). Same rule as the PR gate.
    """
    picked = sorted({f for s in step_results if s.get("status") == "applied" for f in (s.get("resolved_files") or [])
                     if f in (s.get("changed_files") or []) and f not in planned})
    return [f"Picked by the executor when it was asked which files to change: {', '.join(picked)}. These count as planned; "
            "judge whether changing them serves the goal."] if picked else []


def _not_a_file(root: str | os.PathLike[str], path: str) -> bool:
    return is_placeholder(path) or os.path.isdir(os.path.join(root, path))


def earlier_findings(step_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the run's earlier steps did and saw, as one short tool observation (none: empty list)."""
    notes = []
    for result in step_results[-_EARLIER_STEPS:]:
        seen = [str(o.get("result", ""))[:_FINDING_CHARS] for o in (result.get("observations") or [])[-3:]]
        notes.append({"step": result.get("step_id"), "description": result.get("description"),
                      "status": result.get("status"), "changed_files": result.get("changed_files") or [],
                      "found": seen})
    return [{"tool": "earlier_steps", "result": notes}] if notes else []


async def choose_targets(runner: Any, model: str, goal: str, step: dict[str, Any], hints: list[str],
                         context_items: list[dict[str, Any]]) -> tuple[list[str], str]:
    """Ask the executor which real files the step changes; ``([], reason)`` when it names none."""
    from agent import run_resume
    from agent.prompts import build_target_prompt

    problem = ""
    for _ in range(2):
        prompt = build_target_prompt(goal=goal, step=step, hints=hints, context_items=context_items, problem=problem)
        try:
            raw = await runner._chat_json(model, prompt, role="executor")
        except Exception as exc:
            if run_resume.is_outage_error(exc):
                raise  # no brain: the run is paused and resumed, not failed
            problem = str(exc)[:200] or type(exc).__name__
            continue
        named = raw.get("files") if isinstance(raw, dict) else None
        named = [named] if isinstance(named, str) else named if isinstance(named, list) else []
        chosen, problems = [], []
        for name in named[:_MAX_TARGETS]:
            path = project_path(runner.tools.root, name)
            refusal = f"{name!r} is not a file name" if _not_a_file(runner.tools.root, path) else runner.tools.refusal(path)
            if refusal:
                problems.append(refusal)
            elif path not in chosen:
                chosen.append(path)
        if chosen:
            return chosen, ""
        problem = "; ".join(problems) or 'the answer had no "files" list'
    return [], problem


@dataclass
class FileView:
    """One file as the model is shown it. ``shown`` is '' for a file that does not exist yet."""

    path: str
    text: str
    shown: str = ""
    partial: bool = False


async def load_view(runner: Any, path: str, step: dict[str, Any]) -> FileView:
    """The file's current content from where the edits live; raises ``PreviewUnavailable``."""
    from agent.mcp_client import MCPUnavailableError
    from agent.write_gate import PreviewUnavailable, _current_text, _host_text

    try:
        text = await _current_text(runner, path)
    except PreviewUnavailable as exc:
        if not isinstance(exc.__cause__, MCPUnavailableError):
            raise
        # The sandbox is gone, so the write below falls back to the host too. This run's own
        # writes never reached the host copy: prefer what was applied.
        applied = getattr(runner, "_applied_content", None) or {}
        written = {posixpath.normpath(name): content for name, content in applied.items()}
        name = posixpath.normpath(path)
        text = written[name] if name in written else await _host_text(runner, path)
    if len(text) <= MAX_SHOWN_CHARS:
        return FileView(path, text, text)
    return FileView(path, text, _excerpt(text, step), partial=True)


def changed_this_run(runner: Any, path: str, changed_files: list[str]) -> bool:
    """True when a verified write already landed on *path* in this step or an earlier one."""
    done = [*changed_files, *(getattr(runner, "_applied_content", None) or {})]
    return posixpath.normpath(path) in {posixpath.normpath(p) for p in done}


def no_change_needed(runner: Any, answer: Answer, target: str, changed_files: list[str]) -> bool:
    """Accept ``ACTION: none`` only for the file this step targets, once this run has changed it."""
    same = posixpath.normpath(answer.path) == posixpath.normpath(target)
    return same and changed_this_run(runner, target, changed_files)


async def follow_answer(runner: Any, answer: Answer, view: FileView,
                        step: dict[str, Any]) -> tuple[FileView, str]:
    """The view *answer* applies to, and what to tell the model if it must look at that file first.

    The model may name another file than the one it was shown. An edit or an addition is safe
    there; writing the whole of an existing file it never saw would throw its content away.
    """
    from agent.write_gate import PreviewUnavailable

    if answer.action == "none" or posixpath.normpath(answer.path) == posixpath.normpath(view.path):
        return view, ""
    try:
        other = await load_view(runner, answer.path, step)
    except PreviewUnavailable as exc:
        return view, f"{answer.path} could not be read ({exc}). Name one real file."
    if other.text and answer.action in ("create", "replace"):
        return other, f"{answer.path} already exists. Its current content is shown now: change only what the step needs."
    return other, ""


def _excerpt(text: str, step: dict[str, Any]) -> str:
    """The top of a large file plus the parts the step's own words point at."""
    lines = text.splitlines()
    keep: set[int] = set()
    used = 0

    def add(index: int, limit: int) -> bool:
        nonlocal used
        if index in keep:
            return True
        if used + len(lines[index]) + 1 > limit:
            return False
        keep.add(index)
        used += len(lines[index]) + 1
        return True

    for i in range(len(lines)):
        if not add(i, _HEAD_CHARS):
            break
    for centre in _points_of_interest(lines, f"{step.get('description', '')} {step.get('acceptance', '')}"):
        for offset in sorted(range(-_WINDOW_LINES, _WINDOW_LINES + 1), key=abs):
            if 0 <= centre + offset < len(lines) and not add(centre + offset, _EXCERPT_CHARS):
                break
    out: list[str] = []
    last = -1
    for i in sorted(keep):
        if i != last + 1:
            out.append(f"[... {i - last - 1} lines not shown ...]")
        out.append(lines[i])
        last = i
    if last < len(lines) - 1:
        out.append(f"[... {len(lines) - 1 - last} lines not shown ...]")
    return "\n".join(out)


def _points_of_interest(lines: list[str], words: str) -> list[int]:
    """Line numbers the step mentions (``x.py:487``), then lines holding its rarer identifiers."""
    found = [int(n) - 1 for n in re.findall(r"(?:\.\w+:|\blines? )(\d+)", words)]
    for term in dict.fromkeys(re.findall(r"[A-Za-z_]\w{4,}", words)):
        hits = [i for i, line in enumerate(lines) if term in line]
        if len(hits) <= 5:
            found.extend(hits)
    return [i for i in dict.fromkeys(found) if 0 <= i < len(lines)]


@dataclass
class Answer:
    """The model's file change, as parsed: whole content, or (search lines, replacement lines) pairs."""

    path: str
    action: str
    content: str = ""
    edits: list[tuple[list[str], list[str]]] = field(default_factory=list)
    others: list[str] = field(default_factory=list)  # further files the same reply also changes
    target: str = ""  # the file this request was for, when others were asked for separately


# Models decorate these two lines: **FILE:** `a.py`, ### File: a.py, **ACTION: edit**.
_FILE = re.compile(r"(?<![A-Za-z])FILE[*_`]{0,3}:", re.I)
_ACTION = re.compile(r"(?<![A-Za-z])ACTION[*_`]{0,3}:[\s*_`]{0,6}(create|replace|append|edit|none)(?![A-Za-z0-9])", re.I)
_EDIT_MARK = re.compile(r"^[ \t]{0,3}(?:<{5,9}|>{5,9})(?![<>])", re.M)  # any spelling of a SEARCH/REPLACE marker
_SEARCH, _SPLIT, _REPLACE = "<<<<<<< SEARCH", "=======", ">>>>>>> REPLACE"


@dataclass
class _Header:
    path: str
    action: str
    rest: str  # what follows the action on its own line
    next_line: int

    def body(self, lines: list[str]) -> str:
        return "\n".join([self.rest, *lines[self.next_line:]])


def _label_value(line: str) -> str | None:
    """What follows ``FILE:`` on *line*, without the bold marks and quotes around it; None without a label."""
    label = _FILE.search(line)
    if not label:
        return None
    value = line[label.end():].strip()
    for mark in ("***", "**", "__", "*", "_"):
        if line[:label.start()].endswith(mark):  # the bold opened before the label closes after it
            value = value[len(mark):] if value.startswith(mark) else value.removesuffix(mark)
            break
    value = value.strip()
    if len(value) > 4 and value.startswith("**") and value.endswith("**"):
        value = value[2:-2]
    return re.sub(r"[`'\"]?[ ]*[,;|][ ]*$", "", value).strip("`'\" ")  # FILE: `a.py`, ACTION: edit


def _read_header(lines: list[str], start: int = 0) -> _Header | None:
    """The FILE/ACTION pair that begins on line *start*."""
    line = lines[start]
    action, at = _ACTION.search(line), start
    if action:
        before = line[:action.start()]
        name = before.rstrip(" \t*_`#>")  # marks touching the name may be part of it: _private_
        line = name + (before[len(name):].split() or [""])[0] if before[len(name):len(name) + 1].strip() else name
    path = _label_value(line)
    if path is None:
        return None
    if not action:
        at = next((i for i in range(start + 1, len(lines)) if lines[i].strip()), start)
        action = _ACTION.match(lines[at].lstrip(" \t*_`#>")) if at > start else None
        if not action:
            return None
    rest = re.sub(r"^(?:[*_]|`{1,2}(?!`))+", "", action.string[action.end():])
    return _Header(path, action.group(1).lower(), rest, at + 1)


def _first_header(lines: list[str]) -> _Header | None:
    return next((h for i in range(len(lines)) if (h := _read_header(lines, i))), None)


def parse_answer(raw: str, fallback_path: str, root: str | os.PathLike[str] | None = None) -> Answer | None:
    """Read a ``FILE:``/``ACTION:`` answer; None when it is malformed or cut off."""
    lines = raw.replace("\r\n", "\n").split("\n")
    header = _first_header(lines)
    if not header:
        return None
    path = header.path or fallback_path
    if header.action == "none":
        return Answer(path, "none")
    if header.action == "edit":
        edits, others = _parse_edits(header.body(lines), path, root)
        return Answer(path, "edit", edits=edits, others=others) if edits else None
    block = _fenced_block(header.body(lines))
    if block is None:
        return None
    content, after = block
    following = _read_header(after.split("\n")) if after else None
    if path.lower().endswith((".md", ".mdx")) and after and not following:
        # Either that fence belonged to the document or chatter follows it: asking again is the only safe answer.
        return None
    others = [following.path] if following and _spelling(root, following.path) != _spelling(root, path) else []
    return Answer(path, header.action, content=content, others=others)


def _spelling(root: str | os.PathLike[str] | None, path: str) -> str:
    return posixpath.normpath(project_path(root, path) if root is not None else path)


def _names_file(lines: list[str], at: int, own: str, root: str | os.PathLike[str] | None) -> str | None:
    """The file (in its one spelling) that line *at* introduces between two edit blocks; None for prose.

    A full header always counts, and so does a lone ``FILE:`` label with a file-like name or one word
    (``Dockerfile``): the file may exist only in the sandbox. A bare heading (``### b.txt``) counts only for the answer's own
    file or one that exists here, so ``### 1.2`` or a quoted note changes nothing.
    """
    header = _read_header(lines, at)
    if header:
        return _spelling(root, header.path) if header.path else own
    text = lines[at].strip()
    if not text or len(text) > 300:
        return None
    label = _label_value(text)
    named = label and re.search(r"[\w\])]\.\w{1,10}$|\w/[\w.]", label)
    # A line that is only the label and one word names a file too (Dockerfile); a quoted note does not.
    alone = label and _FILE.match(text.lstrip(" \t*_`#"))
    if (named or alone) and " " not in label:
        return _spelling(root, label)
    bare = re.sub(r"^[#>\s]*(?:\d{1,3}[.)]\s+)?", "", text)
    for name in dict.fromkeys((label, bare, bare.strip("*`: "), bare.strip("*_`: "))):
        if name and ("." in name or "/" in name or name == own):
            spelled = _spelling(root, name)
            if spelled == own or _is_file(root, spelled):
                return spelled
    return None


def _is_file(root: str | os.PathLike[str] | None, name: str) -> bool:
    try:
        return root is not None and os.path.isfile(os.path.join(root, name))
    except (OSError, ValueError):
        return False


def _fenced_block(body: str) -> tuple[str, str] | None:
    """The first fenced block's content and the text after it; None when it is never closed.

    A fence with a language inside the block opens a nested one, and the next bare fence closes that.
    """
    lines = body.replace("\r\n", "\n").strip().split("\n")
    opened = re.match(r"(`{3,})", lines[0])
    if not opened:
        return None
    nested = 0
    for number, line in enumerate(lines[1:], 1):
        fence = re.match(r"(`{3,})(.*)$", line)
        if not fence or len(fence.group(1)) < len(opened.group(1)):
            continue
        if fence.group(2).strip():
            nested += 1
        elif nested:
            nested -= 1
        else:
            return "\n".join(lines[1:number]), "\n".join(lines[number + 1:]).strip()
    return None


def _parse_edits(body: str, path: str, root: str | os.PathLike[str] | None = None,
                 ) -> tuple[list[tuple[list[str], list[str]]] | None, list[str]]:
    """This file's SEARCH/REPLACE blocks (None if any is unfinished or ambiguous) and the other files named."""
    edits: list[tuple[list[str], list[str]]] = []
    others: list[str] = []
    part: str | None = None
    own = current = _spelling(root, path)
    search: list[str] = []
    replace: list[str] = []
    lines = body.replace("\r\n", "\n").split("\n")
    for at, line in enumerate(lines):
        mark = line.rstrip()
        if mark == _SEARCH:
            if part is not None:
                return None, others
            part, search, replace = "search", [], []
        elif mark == _SPLIT and part is not None:
            if part == "replace":
                return None, others  # a second divider: which one splits the block is a guess
            part = "replace"
        elif mark == _REPLACE:
            if part != "replace":
                return None, others
            if current == own:
                edits.append((search, replace))
            elif current not in others:
                others.append(current)
            part = None
        elif part is not None:
            (search if part == "search" else replace).append(line)
        else:
            current = _names_file(lines, at, own, root) or current
    return (None if part is not None else edits or None), others


def was_cut_off(raw: str) -> bool:
    """True when the answer starts a block it never finishes."""
    if raw.count(_SEARCH) > raw.count(_REPLACE):
        return True
    return _first_header(raw.split("\n")) is not None and "```" in raw and not raw.rstrip().endswith("```") and _SEARCH not in raw


def format_feedback(raw: str) -> str:
    """What to tell the model about an answer that could not be read."""
    fences = " If the content has ``` lines, open and close it with ```` instead, with nothing after it."
    if was_cut_off(raw):
        return ("Your response was TRUNCATED, or has text after its last block. Use ACTION: edit with "
                "small SEARCH/REPLACE blocks for only the lines that change." + fences)
    return ("Your response is missing the FILE:/ACTION: format, or a block in it is malformed. Return ONLY "
            "FILE: <path>, ACTION: edit|create|replace|append, and the block(s) that action needs. "
            "A SEARCH/REPLACE block can't contain a line that is only =======; choose other lines." + fences)


def apply_answer(answer: Answer, view: FileView, clean: Any) -> tuple[str | None, str]:
    """The file as *answer* leaves it, or ``(None, what to fix)``. *clean* tidies model-written text."""
    if answer.action == "none":
        return None, "ACTION: none is not accepted here: the target file still needs this step's edit."
    if answer.others:
        return None, (f"Your answer also changes {', '.join(answer.others[:3])}, and nothing was written. This request "
                      f"is for one file: return only the change to {answer.target or view.path or answer.path}.")
    if answer.action == "edit":
        return _changed(answer, view, *_apply_edits(answer.edits, view.text, answer.path))
    if answer.action == "append":
        if not answer.content.strip():
            return None, "Your answer adds nothing. Return the text to add, or use ACTION: edit."
        joint = "\n" if view.text else ""  # a blank line between a finished last line and the addition
        return view.text + joint + answer.content.rstrip("\n") + "\n", ""
    if view.partial:
        return None, (f"{answer.path} is too large to replace whole and you saw only part of it. "
                      "Use ACTION: edit with SEARCH/REPLACE blocks, or ACTION: append.")
    if view.text.strip() and not answer.content.strip():
        return None, f"Your answer would leave {answer.path} empty. Return its content, or use ACTION: edit."
    return _changed(answer, view, clean(answer.content), "")


def _changed(answer: Answer, view: FileView, text: str | None, problem: str) -> tuple[str | None, str]:
    """Refuse an answer that leaves an existing file as it is: it is not this step's change."""
    if text is not None and view.text and text == view.text:
        return None, (f"Your answer changes nothing in {answer.path}. Return the edit this step needs, or "
                      "ACTION: none if an earlier edit in this run already made it.")
    return text, problem


_MIN_LINE_START = 20  # characters; a shorter start of a line says too little about which line is meant


def _apply_edits(edits: list[tuple[list[str], list[str]]], text: str, path: str = "") -> tuple[str | None, str]:
    if not text:
        return None, "That file does not exist yet, so there is nothing to edit. Use ACTION: create."
    lines = text.split("\n")
    for number, (search, replace) in enumerate(edits, 1):
        if not any(line.strip() for line in search):
            return None, f"Edit {number}: SEARCH is empty. Copy the lines to change, or use ACTION: append."
        places = _places(lines, search)
        if not places:
            places, search, replace = _line_starts(lines, search, replace)
        if not places and path.lower().endswith(".md"):
            places, search, replace = _under_heading(lines, search, replace)
        if len(places) != 1:
            advice = "Add surrounding lines to it." if places else _advice(lines, search, replace, path)
            return None, (f"Edit {number}: SEARCH matches {len(places)} places in the file; it must match exactly "
                          f"one. {advice} SEARCH began: {search[0][:120]!r}")
        start, end = places[0], places[0] + len(search)
        crlf = lines[0].endswith("\r")
        lines[start:end] = _spliced(lines[start:end], search, replace, crlf, end == len(lines))
        if len(lines) == start and lines:  # the file's end was deleted: the line before it is the last one now
            lines[-1] = lines[-1].removesuffix("\r")
    return "\n".join(lines), ""


def _spliced(old: list[str], search: list[str], replace: list[str], crlf: bool, at_end: bool) -> list[str]:
    """*replace* in the file's line endings; the lines the edit only quotes stay byte for byte.

    The file's last line has no ending of its own, so what becomes last takes over what it had.
    """
    limit = min(len(search), len(replace))
    head = next((i for i in range(limit) if search[i] != replace[i]), limit)
    tail = next((i for i in range(limit - head) if search[-1 - i] != replace[-1 - i]), limit - head)
    ending = "\r" if old[0].endswith("\r") or (at_end and crlf) else ""
    new = [*old[:head], *(line + ending for line in replace[head:len(replace) - tail]), *old[len(old) - tail:]]
    if at_end and new:
        if head == len(old) < len(new):  # text added after the old last line, which now needs an ending
            new[head - 1] = new[head - 1].removesuffix("\r") + ending
        new[-1] = new[-1].removesuffix("\r") + ("\r" if old[-1].endswith("\r") else "")
    return new


def _line_starts(lines: list[str], search: list[str],
                 replace: list[str]) -> tuple[list[int], list[str], list[str]]:
    """The edit with its last line completed, when the answer quotes only how that line begins.

    Changelog entries are one very long line, so models quote its start as the anchor. It counts only
    when the replacement ends with the same words: the line itself then stays as it is.
    """
    begins = search[-1].rstrip()
    if len(begins.strip()) < _MIN_LINE_START or not replace or replace[-1].rstrip() != begins:
        return [], search, replace
    last = len(search) - 1
    places = [i for i in range(len(lines) - last) if lines[i + last].startswith(begins)
              and [line.rstrip() for line in lines[i:i + last]] == [line.rstrip() for line in search[:-1]]]
    if len(places) != 1:
        return places, search, replace
    whole = lines[places[0] + last].removesuffix("\r")
    return places, [*search[:-1], whole], [*replace[:-1], whole]


_HEADING = re.compile(r"#{1,6} \S")
_ENTRY = re.compile(r"(?:[-*+]|\d{1,9}[.)])\s")
_TITLE = re.compile(r"# change ?log", re.I)
_CODE_FENCE = re.compile(r" {0,3}(`{3,}(?=[^`]*$)|~{3,})")


def _outside_code(lines: list[str]) -> list[int]:
    """The lines of a Markdown text that stand outside fenced code, where a "# comment" is no heading."""
    outside, fence = [], ""
    for i, line in enumerate(lines):
        mark = _CODE_FENCE.match(line)
        if fence:
            if mark and mark[1].startswith(fence) and not line[mark.end():].strip():
                fence = ""
        elif mark:
            fence = mark[1]
        else:
            outside.append(i)
    return outside


def _under_heading(lines: list[str], search: list[str],
                   replace: list[str]) -> tuple[list[int], list[str], list[str]]:
    """The edit reduced to lines added below a heading, when what it quotes around them is inexact.

    It counts only when the replacement keeps every quoted line, so one block of added lines is the whole
    change, when the heading occurs once and when no added entry is in the file yet. What stands in the
    file stays as it is.
    """
    refused: tuple[list[int], list[str], list[str]] = ([], search, replace)
    present = [line.rstrip() for line in lines]
    heading, skipped = _known_heading(present, search)
    if heading is None or replace[:skipped + 1] != search[:skipped + 1]:
        return refused
    quoted, new = [line for line in search[skipped + 1:] if line.strip()], replace[skipped + 1:]
    before: list[str] = []
    block: list[int] = []
    for i, line in enumerate(new):
        if quoted and _same_line(present, quoted[0], line):
            quoted.pop(0)
            before += [] if block else [line]
        elif line.strip() or block:
            block.append(i)
    while block and not new[block[-1]].strip() and block[-1] == len(new) - 1:
        block.pop()
    added = [new[i] for i in block]
    top = _after_quotes(present, heading, before)
    if quoted or not added or top is None or block != list(range(block[0], block[0] + len(added))):
        return refused
    if all(line.rstrip() in ("", *present) for line in added) or _known_entries(present, added):
        return refused
    at = block[0]
    while at and not new[at - 1].strip() and top < len(lines) and not present[top]:  # a quoted blank line, if it is there
        at, top = at - 1, top + 1
    kept = lines[top - 1].removesuffix("\r")
    return [top - 1], [kept], [kept, *added]


def _known_heading(present: list[str], search: list[str]) -> tuple[int | None, int]:
    """Where the heading that *search* starts with stands, and how many quoted lines precede it.

    Only that title may precede it: models put a "# Changelog" on top that is not there. Any other
    heading that is not in the file once leaves the section unclear.
    """
    outside = _outside_code(present)
    for skipped, line in enumerate(search):
        if not line.strip():
            continue
        places = [i for i in outside if present[i] == line.rstrip()]
        if len(places) == 1 and _HEADING.match(line):
            return places[0], skipped
        if not _TITLE.fullmatch(line.rstrip()):
            break
    return None, 0


def _line_meant(present: list[str], quote: str) -> int | None:
    """The one line that *quote* repeats, or begins; ``None`` when it is not clear."""
    start = quote.rstrip().removesuffix("...").removesuffix("…").rstrip()
    whole = [i for i, line in enumerate(present) if line and line == quote.rstrip()]
    found = whole or [i for i, line in enumerate(present) if len(start) >= _MIN_LINE_START and line.startswith(start)]
    return found[0] if len(found) == 1 else None


def _same_line(present: list[str], quote: str, line: str) -> bool:
    """True when both are the same words, or two quotes of the same line in the file."""
    if quote.rstrip() == line.rstrip():
        return True
    meant = _line_meant(present, quote)
    return meant is not None and meant == _line_meant(present, line)


def _after_quotes(present: list[str], heading: int, before: list[str]) -> int | None:
    """The line where an addition goes that follows the quotes *before*, or ``None`` when that is not clear.

    A quoted sub-heading leads to where it first stands in the section. The last one is passed over when
    the section does not have it; a missing section, such as a misspelt one below the title, is not.
    Any other quote must stand right there.
    """
    outside, top = set(_outside_code(present)), heading + 1
    for number, quote in enumerate(before, 1):
        at = next((i for i in range(top, len(present)) if present[i]), None)
        if at is not None and (present[at] == quote.rstrip() or _line_meant(present, quote) == at):
            top = at + 1
            heading = at if at in outside and _HEADING.match(quote) else heading
            continue
        level = _level(present[heading])
        if not _HEADING.match(quote) or _level(quote) <= level:
            return None
        ends = (i for i in range(heading + 1, len(present))
                if i in outside and _HEADING.match(present[i]) and _level(present[i]) <= level)
        found = [i for i in range(top, next(ends, len(present))) if i in outside and present[i] == quote.rstrip()]
        if found:
            heading, top = found[0], found[0] + 1
        elif level == 1 or any(_HEADING.match(later) for later in before[number:]):
            return None
    return top


def _level(heading: str) -> int:
    return len(heading) - len(heading.lstrip("#"))


def _known_entries(present: list[str], added: list[str]) -> list[str]:
    """The list entries among *added* that the file already has, in full or in part."""
    return [line for line in added if _ENTRY.match(line)
            and (line.rstrip() in present or _line_meant(present, line) is not None)]


def _advice(lines: list[str], search: list[str], replace: list[str], path: str) -> str:
    """What to do about a SEARCH that is not in the file, with the lines that really follow its heading."""
    advice = "Copy the lines exactly as shown in the current file, with their indentation."
    if not path.lower().endswith(".md"):
        return advice
    present = [line.rstrip() for line in lines]
    quoted = {line.rstrip() for line in search}
    known = _known_entries(present, [line for line in replace if line.rstrip() not in quoted])
    if known:
        return (f"This line is already in the file: {known[0][:120]!r}. Leave it out; if it was the whole change and "
                "an earlier edit in this run added it, answer ACTION: none.")
    heads = [present[i] for i in _outside_code(present) if _HEADING.match(present[i])]
    missing = next((s.rstrip() for s in search if _HEADING.match(s) and not _TITLE.fullmatch(s.rstrip())
                    and s.rstrip() not in heads), None)
    if missing:
        sections = [line[:120] for line in heads if _level(line) <= _level(missing)][:4]
        return f"{advice} The file has no heading {missing[:120]!r}. Its first headings are: {sections}."
    quoted_heads = [line.rstrip() for line in search if _HEADING.match(line) and not _TITLE.fullmatch(line.rstrip())]
    heading, _ = _known_heading(present, quoted_heads[:1])
    if heading is None or len(present[heading]) > 200:
        return advice
    after = [line[:120] for line in present[heading + 1:heading + 12] if line][:3]
    return (f"{advice} To add lines below that heading, SEARCH only the line {present[heading]!r} and REPLACE it with "
            f"that line and yours. What follows it in the file begins: {after}.")


def _places(lines: list[str], wanted: list[str]) -> list[int]:
    """Where *wanted* occurs: exactly, else ignoring only trailing whitespace."""
    span = range(len(lines) - len(wanted) + 1)
    exact = [i for i in span if lines[i:i + len(wanted)] == wanted]
    if exact:
        return exact
    loose = [w.rstrip() for w in wanted]
    return [i for i in span if [line.rstrip() for line in lines[i:i + len(wanted)]] == loose]


async def generate_answer(runner: Any, model: str, messages: list[dict[str, str]],
                          target: str, own_turn: list[str] | None = None) -> tuple[Answer | None, str]:
    """One write request, with one reformatting pass for an answer that is complete but misshapen.

    A second file in the reply is left out silently only when it is in *own_turn*: the step asks for it separately.
    """
    from agent.prompts import build_reformat_prompt

    response = await runner._chat_text(model, messages)
    root = runner.tools.root
    answer = parse_answer(response, target, root)
    # A cut-off answer must be asked for again: reformatting would close it and pass it off as whole.
    if answer is None and not was_cut_off(response):
        answer = parse_answer(await runner._chat_text(model, build_reformat_prompt(response)), target, root)
        if answer is not None and _EDIT_MARK.search(response) and answer.action != "edit":
            answer = None  # small edits reshaped into a whole file would drop every line they left out
    if answer is not None:
        answer.path = project_path(root, answer.path)
        answer.target = target
        # The target's own turn is this one: leaving its edit out would lose it.
        separate = {_spelling(root, f) for f in own_turn or []} - {_spelling(root, target)}
        answer.others = [f for f in answer.others if _spelling(root, f) not in separate]
    return answer, response
