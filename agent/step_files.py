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


# Models decorate the two header lines: **FILE:** `a.py`, ### FILE: a.py, or a bold line.
_DECOR = r"[*_#>`]{0,4}"
_FILE_LINE = re.compile(rf"\s{{0,3}}{_DECOR} ?FILE:")
_HEADER = re.compile(
    r"FILE:[*`]{0,4}[ \t]*(?P<path>[^\r\n]+)"
    rf"\s*{_DECOR} ?ACTION:{_DECOR}[ \t]*{_DECOR}"
    r"(?P<action>create|replace|append|edit|none)\b(?:[*_`]{1,4}(?=\s|$))?")
_OTHER_FILE = re.compile(r"#{1,6} +[*`]*[\w./-]+\.\w+[*`:]*$")  # "### b.txt" between two blocks
_SEARCH, _SPLIT, _REPLACE = "<<<<<<< SEARCH", "=======", ">>>>>>> REPLACE"


def parse_answer(raw: str, fallback_path: str) -> Answer | None:
    """Read a ``FILE:``/``ACTION:`` answer; None when it is malformed or cut off."""
    header = _HEADER.search(raw)
    if not header:
        return None
    path = header.group("path").strip().strip("`'\"* ") or fallback_path
    if header.group("action") == "none":
        return Answer(path, "none")
    body = raw[header.end():]
    if header.group("action") == "edit":
        edits = _parse_edits(body)
        return Answer(path, "edit", edits=edits) if edits else None
    block = _fenced_block(body)
    if block is None:
        return None
    content, after = block
    if path.lower().endswith((".md", ".mdx")) and after and not _FILE_LINE.match(after):
        # Either that fence belonged to the document or chatter follows it: asking again is the only safe answer.
        return None
    return Answer(path, header.group("action"), content=content)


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


def _parse_edits(body: str) -> list[tuple[list[str], list[str]]] | None:
    """SEARCH/REPLACE blocks, or None if any is unfinished or ambiguous."""
    edits: list[tuple[list[str], list[str]]] = []
    part: str | None = None
    search: list[str] = []
    replace: list[str] = []
    for line in body.replace("\r\n", "\n").split("\n"):
        mark = line.rstrip()
        if mark == _SEARCH:
            if part is not None:
                return None
            part, search, replace = "search", [], []
        elif mark == _SPLIT and part is not None:
            if part == "replace":
                return None  # a second divider: which one splits the block is a guess
            part = "replace"
        elif mark == _REPLACE:
            if part != "replace":
                return None
            edits.append((search, replace))
            part = None
        elif part == "search":
            search.append(line)
        elif part == "replace":
            replace.append(line)
        elif _FILE_LINE.match(mark) or _OTHER_FILE.match(mark):
            break  # what follows belongs to another file, never to this one
    return None if part is not None else edits or None


def was_cut_off(raw: str) -> bool:
    """True when the answer starts a block it never finishes."""
    if raw.count(_SEARCH) > raw.count(_REPLACE):
        return True
    return bool(_HEADER.search(raw)) and "```" in raw and not raw.rstrip().endswith("```") and _SEARCH not in raw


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
    if answer.action == "edit":
        return _changed(answer, view, *_apply_edits(answer.edits, view.text))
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


def _apply_edits(edits: list[tuple[list[str], list[str]]], text: str) -> tuple[str | None, str]:
    if not text:
        return None, "That file does not exist yet, so there is nothing to edit. Use ACTION: create."
    lines = text.split("\n")
    for number, (search, replace) in enumerate(edits, 1):
        if not any(line.strip() for line in search):
            return None, f"Edit {number}: SEARCH is empty. Copy the lines to change, or use ACTION: append."
        places = _places(lines, search)
        if len(places) != 1:
            advice = ("Add surrounding lines to it." if places else
                      "Copy the lines exactly as shown in the current file, with their indentation.")
            return None, (f"Edit {number}: SEARCH matches {len(places)} places in the file; it must match exactly "
                          f"one. {advice} SEARCH began: {search[0][:120]!r}")
        start = places[0]
        ending = "\r" if lines[start].endswith("\r") else ""
        lines[start:start + len(search)] = [line + ending for line in replace]
    return "\n".join(lines), ""


def _places(lines: list[str], wanted: list[str]) -> list[int]:
    """Where *wanted* occurs: exactly, else ignoring only trailing whitespace."""
    span = range(len(lines) - len(wanted) + 1)
    exact = [i for i in span if lines[i:i + len(wanted)] == wanted]
    if exact:
        return exact
    loose = [w.rstrip() for w in wanted]
    return [i for i in span if [line.rstrip() for line in lines[i:i + len(wanted)]] == loose]


async def generate_answer(runner: Any, model: str, messages: list[dict[str, str]],
                          target: str) -> tuple[Answer | None, str]:
    """One write request, with one reformatting pass for an answer that is complete but misshapen."""
    from agent.prompts import build_reformat_prompt

    response = await runner._chat_text(model, messages)
    answer = parse_answer(response, target)
    # A cut-off answer must be asked for again: reformatting would close it and pass it off as whole.
    if answer is None and not was_cut_off(response):
        answer = parse_answer(await runner._chat_text(model, build_reformat_prompt(response)), target)
        if answer is not None and _SEARCH in response and answer.action != "edit":
            answer = None  # small edits reshaped into a whole file would drop every line they left out
    if answer is not None:
        answer.path = project_path(runner.tools.root, answer.path)
    return answer, response
