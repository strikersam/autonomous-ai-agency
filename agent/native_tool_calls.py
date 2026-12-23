"""agent/native_tool_calls.py — read a tool choice a model wrote in its own format.

The executor asks for ``{"tool": ..., "args": {...}}``. Models trained on native tool
calling sometimes answer with their own markup instead, which holds no JSON object the
executor understands, so the step failed after four identical attempts:

* GLM: ``<tool_call>read_file<arg_key>path</arg_key><arg_value>a.md</arg_value></tool_call>``
* Hermes / Qwen: ``<tool_call>{"name": "read_file", "arguments": {"path": "a.md"}}</tool_call>``
* Qwen coder: ``<tool_call><function=read_file><parameter=path>a.md</parameter></function></tool_call>``

This only translates. The result takes the same path as any JSON choice: the tool name
is validated, and governance and the write gate still decide whether it runs.
"""
from __future__ import annotations

import json
import re
from typing import Any

_THINKING = re.compile(r"<(reasoning|think)>.*?(?:</\1>|\Z)", re.S)
# Closing tag required: a reply cut off mid-call must not run with half its arguments.
_BLOCK = re.compile(r"<tool_call>(.*?)</tool_call>", re.S)
_GLM = re.compile(r"\s*([\w./:-]+)\s*((?:<arg_key>.*?</arg_key>\s*<arg_value>.*?</arg_value>\s*)*)", re.S)
_GLM_ARG = re.compile(r"<arg_key>(.*?)</arg_key>\s*<arg_value>(.*?)</arg_value>", re.S)
_CODER = re.compile(r"\s*<function=([\w./:-]+)>(.*?)</function>\s*", re.S)
_CODER_ARG = re.compile(r"<parameter=([\w-]+)>\n?(.*?)\n?</parameter>", re.S)
# Markup carries no types. These hold text even when it looks like JSON (a file's content).
_TEXT_ARGS = frozenset({
    "body", "cmd", "code", "command", "content", "instruction", "key", "message", "name",
    "new_string", "old_string", "path", "pattern", "query", "reason", "target", "text",
    "title", "url", "value",
})


def _typed(key: str, value: str) -> Any:
    if key in _TEXT_ARGS:
        return value
    try:
        parsed = json.loads(value)
    except ValueError:
        return value
    return parsed if isinstance(parsed, (bool, int, float, list, dict)) else value


def _from_json(body: str) -> dict[str, Any] | None:
    try:
        call = json.loads(body)
    except ValueError:
        return None
    if not isinstance(call, dict) or not isinstance(call.get("name"), str):
        return None
    args = call.get("arguments", {})
    if isinstance(args, str):  # OpenAI style: the arguments are a JSON string
        try:
            args = json.loads(args)
        except ValueError:
            return None
    return {"tool": call["name"], "args": args} if isinstance(args, dict) else None


def parse_native_tool_call(raw: str) -> dict[str, Any] | None:
    """The first native tool call in *raw* as ``{"tool", "args"}``, or ``None``.

    ``None`` also when a JSON object starts before the markup: then the markup is text
    inside a normal answer, such as the content of a file being written.
    """
    text = _THINKING.sub("", raw or "")
    block = _BLOCK.search(text)
    if block is None or re.search(r"\{\s*[\"']", text[:block.start()]):
        return None
    body = block.group(1)
    if body.lstrip().startswith("{"):
        return _from_json(body)
    for shape, arg in ((_CODER, _CODER_ARG), (_GLM, _GLM_ARG)):
        match = shape.fullmatch(body)
        if match:
            args = {k.strip(): _typed(k.strip(), v) for k, v in arg.findall(match.group(2))}
            return {"tool": match.group(1), "args": args}
    return None
