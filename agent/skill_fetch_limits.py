"""Size limits for SKILL.md files fetched from third-party GitHub registries.

A registry is someone else's repository, so nothing bounds the size of the
files it serves: without a cap the backend reads and holds a file of any size.
A file over either limit is skipped with one warning that names it.
"""

from __future__ import annotations

import base64
import logging
from typing import Any

import httpx

log = logging.getLogger("qwen-proxy")

MAX_SKILL_BYTES = 256 * 1024
MAX_FRONTMATTER_BYTES = 64 * 1024


class SkillTooLarge(Exception):
    """A fetched skill file is over a size limit; the message says which."""


def check_skill_text(text: str) -> None:
    """Raise ``SkillTooLarge`` if *text* or its YAML frontmatter is over the limit."""
    size = len(text.encode("utf-8"))
    if size > MAX_SKILL_BYTES:
        raise SkillTooLarge(f"{size} bytes, over the {MAX_SKILL_BYTES}-byte limit")
    if text.startswith("---"):
        end = text.find("\n---", 3)
        front = len(text[:end].encode("utf-8")) if end != -1 else 0
        if front > MAX_FRONTMATTER_BYTES:
            raise SkillTooLarge(
                f"frontmatter is {front} bytes, over the {MAX_FRONTMATTER_BYTES}-byte limit"
            )


async def get_capped_text(client: httpx.AsyncClient, url: str) -> str | None:
    """GET *url* and return its text, or ``None`` on a non-200 answer.

    Reads at most ``MAX_SKILL_BYTES`` + 1 bytes, so an oversized body is never
    held whole. Raises ``SkillTooLarge`` when the body or its frontmatter is too big.
    """
    async with client.stream("GET", url) as r:
        if r.status_code != 200:
            return None
        buf = bytearray()
        async for chunk in r.aiter_bytes():
            buf.extend(chunk)
            if len(buf) > MAX_SKILL_BYTES:
                raise SkillTooLarge(f"over the {MAX_SKILL_BYTES}-byte limit")
    text = buf.decode("utf-8", errors="replace")
    check_skill_text(text)
    return text


def decode_contents_api(data: dict[str, Any]) -> str:
    """Decode a GitHub contents-API file, checking its declared size before decoding."""
    size = data.get("size")
    if isinstance(size, int) and size > MAX_SKILL_BYTES:
        raise SkillTooLarge(f"{size} bytes, over the {MAX_SKILL_BYTES}-byte limit")
    text = base64.b64decode(data.get("content", "")).decode("utf-8", errors="replace")
    check_skill_text(text)
    return text


def log_skipped(registry_id: str, path: str, exc: SkillTooLarge) -> None:
    """One warning per skipped file, naming the registry and path."""
    log.warning("Skill registry %s: skipped %s (%s)", registry_id, path, exc)
