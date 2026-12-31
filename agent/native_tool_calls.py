"""agent/native_tool_calls.py — read a look-only tool choice a model wrote in its own format.

The executor asks for ``{"tool": ..., "args": {...}}``. Models trained on native tool
calling sometimes answer with their own markup instead, which holds no JSON object the
executor understands, so the step failed after four identical attempts:

* GLM: ``<tool_call>read_file<arg_key>path</arg_key><arg_value>a.md</arg_value></tool_call>``
* Hermes / Qwen: ``<tool_call>{"name": "read_file", "arguments": {"path": "a.md"}}</tool_call>``
* Qwen coder: ``<tool_call><function=read_file><parameter=path>a.md</parameter></function></tool_call>``

Markup in a reply can also be something the model only quotes, from a web page or an
issue it read. So this accepts just the tools in ``_TOOLS``, which look at the workspace
or end the inspection. A native call to anything that writes, runs or reaches out is not
translated: the model is asked for JSON, as before.
"""
from __future__ import annotations

import json
import re
from typing import Any

# Every accepted tool, its arguments with their types, and the ones it cannot do without.
_TOOLS: dict[str, tuple[dict[str, type], frozenset[str]]] = {
    "read_file": ({"path": str, "offset": int}, frozenset({"path"})),
    "head_file": ({"path": str, "lines": int}, frozenset({"path"})),
    "list_files": ({"path": str, "limit": int}, frozenset()),
    "file_index": ({"path": str, "max_entries": int}, frozenset()),
    "search_code": ({"query": str, "limit": int}, frozenset({"query"})),
    "finish": ({"reason": str}, frozenset()),
}
_OPEN, _CLOSE = "<tool_call>", "</tool_call>"
_MAX_BODY = 4000  # look-only arguments are short; also bounds the work done below
_THINKING = re.compile(r"\s*<(reasoning|think)>.*?</\1>", re.S)
_MARKUP = re.compile(r"</?(?:tool_call|arg_key|arg_value|function|parameter|think|reasoning)\b")
_NUMBER = re.compile(r"\d{1,6}")


def _pairs(body: str, start: str, middle: str, end: str) -> list[tuple[str, str]] | None:
    """All ``start key middle value end`` groups in *body*, or None if anything is left over."""
    pairs: list[tuple[str, str]] = []
    rest = body.strip()
    while rest:
        if not rest.startswith(start):
            return None
        key, found, rest = rest[len(start):].partition(middle)
        value, closed, rest = rest.partition(end)
        if not found or not closed or _MARKUP.search(key + " " + value):
            return None
        pairs.append((key.strip(), value.strip()))
        rest = rest.lstrip()
    return pairs


def _checked(tool: str, pairs: list[tuple[str, Any]] | None) -> dict[str, Any] | None:
    """The call, if *tool* is accepted and every argument is known, typed and given once."""
    if pairs is None or tool not in _TOOLS:
        return None
    types, required = _TOOLS[tool]
    args: dict[str, Any] = {}
    for key, value in pairs:
        if types.get(key) is int and isinstance(value, str) and _NUMBER.fullmatch(value):
            value = int(value)
        if key in args or key not in types or type(value) is not types[key]:
            return None
        args[key] = value
    if any(args.get(key) in (None, "") for key in required):
        return None
    return {"tool": tool, "args": args}


def _parse_body(body: str) -> dict[str, Any] | None:
    if body.startswith("{"):
        try:
            call = json.loads(body)
        except ValueError:
            return None
        if set(call) != {"name", "arguments"} or not isinstance(call["arguments"], dict):
            return None
        return _checked(str(call["name"]), list(call["arguments"].items()))
    if body.startswith("<function="):
        if not body.endswith("</function>"):
            return None
        name, found, rest = body[len("<function="):-len("</function>")].partition(">")
        return _checked(name.strip(), _pairs(rest, "<parameter=", ">", "</parameter>")) if found else None
    name, found, rest = body.partition("<arg_key>")
    # GLM closes the key and opens the value as two tags; join them into one separator.
    joined = re.sub(r"</arg_key>\s{0,20}<arg_value>", "</arg_key>", found + rest)
    return _checked(name.strip(), _pairs(joined, "<arg_key>", "</arg_key>", "</arg_value>"))


def parse_native_tool_call(raw: str) -> dict[str, Any] | None:
    """The look-only call that ends *raw*, as ``{"tool", "args"}``, or ``None``.

    ``None`` whenever it is not plainly the model's own choice: text or JSON follows it,
    JSON or a quote mark precedes it, there is more than one, or any part does not fit.
    """
    text = raw or ""
    thinking = _THINKING.match(text)
    text = (text[thinking.end():] if thinking else text).strip()
    before, opened, rest = text.partition(_OPEN)
    if not opened or not rest.endswith(_CLOSE):
        return None
    body = rest[:-len(_CLOSE)].strip()
    if len(body) > _MAX_BODY or _OPEN in body or _CLOSE in body:
        return None
    if any(mark in before for mark in "{`\"") or _MARKUP.search(before):
        return None
    return _parse_body(body)
