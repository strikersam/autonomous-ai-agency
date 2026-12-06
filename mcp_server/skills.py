"""MCP Skills extension (``io.modelcontextprotocol/skills``) for the MCP server.

Serves ``harness/skills/<name>/`` as ``skill://<name>/<file>`` resources so any
MCP client (Codex, Cursor, mcpfs, a client's own agent) can load the agency's
skills. Wire format: https://skills.extensions.modelcontextprotocol.io/
(spec "beta").

The catalog is built once from disk and serves the bytes it hashed, so a
``resources/read`` always matches the digest ``skills/list`` advertised. Only
files in that index are readable: a URI is looked up, never resolved to a
path, so there is no traversal surface. Symlinks and hidden files are skipped.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import mimetypes
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger("mcp-server")

EXTENSION_ID = "io.modelcontextprotocol/skills"
SKILLS_ROOT = Path(__file__).resolve().parent.parent / "harness" / "skills"
# Spec limits per skill; a skill over either is left out rather than truncated.
MAX_FILES_PER_SKILL = 512
MAX_BYTES_PER_SKILL = 16 * 1024 * 1024
# Skills change only on deploy; clients may cache this long.
TTL_MS = 300_000
_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---", re.S)


class SkillNotFound(LookupError):
    """The requested skill or skill file is not served (JSON-RPC -32602)."""


@dataclass
class _File:
    uri: str
    data: bytes
    digest: str
    mime: str


@dataclass
class Catalog:
    """Skills indexed by SKILL.md URI, and every served file by URI."""

    skills: dict[str, dict[str, Any]] = field(default_factory=dict)
    files: dict[str, _File] = field(default_factory=dict)


def _mime(path: Path) -> str:
    if path.suffix.lower() == ".md":
        return "text/markdown"
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def _frontmatter(text: str) -> dict[str, Any] | None:
    match = _FRONTMATTER_RE.match(text.replace("\r\n", "\n"))
    if not match:
        return None
    try:
        meta = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return None
    return meta if isinstance(meta, dict) else None


def _skill_files(skill_dir: Path) -> list[Path]:
    files = []
    for path in sorted(skill_dir.rglob("*")):
        rel = path.relative_to(skill_dir).parts
        if path.is_symlink() or not path.is_file():
            continue
        if any(p.startswith(".") or p == "__pycache__" for p in rel):
            continue
        files.append(path)
    return files


def _index_skill(skill_dir: Path, catalog: Catalog) -> None:
    """Add one skill to *catalog*, or log why it is left out."""
    meta = _frontmatter((skill_dir / "SKILL.md").read_text(encoding="utf-8", errors="replace"))
    if not meta or meta.get("name") != skill_dir.name or not meta.get("description"):
        log.warning("skills: %s left out (frontmatter name must match folder, description required)", skill_dir.name)
        return
    entries = [(p, p.read_bytes()) for p in _skill_files(skill_dir)]
    if len(entries) > MAX_FILES_PER_SKILL or sum(len(b) for _, b in entries) > MAX_BYTES_PER_SKILL:
        log.warning("skills: %s left out (over the spec's per-skill file or size limit)", skill_dir.name)
        return
    resources = []
    for path, data in entries:
        uri = f"skill://{skill_dir.name}/{path.relative_to(skill_dir).as_posix()}"
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        catalog.files[uri] = _File(uri, data, digest, _mime(path))
        resources.append({"uri": uri, "digest": digest, "size": len(data)})
    entry_uri = f"skill://{skill_dir.name}/SKILL.md"
    # JSON-safe frontmatter: YAML dates and the like become strings.
    frontmatter = {k: v if isinstance(v, (str, int, float, bool, list, dict)) or v is None else str(v)
                   for k, v in meta.items()}
    catalog.skills[entry_uri] = {"uri": entry_uri, "frontmatter": frontmatter, "resources": resources}


def build_catalog(root: Path = SKILLS_ROOT) -> Catalog:
    """Index every ``<root>/<name>/SKILL.md``. A missing root yields an empty catalog."""
    catalog = Catalog()
    if not root.is_dir():
        log.info("skills: %s not present; skills extension not advertised", root)
        return catalog
    for skill_dir in sorted(root.iterdir()):
        if skill_dir.is_dir() and not skill_dir.is_symlink() and (skill_dir / "SKILL.md").is_file():
            _index_skill(skill_dir, catalog)
    log.info("skills: serving %d skills, %d files", len(catalog.skills), len(catalog.files))
    return catalog


_catalog: Catalog | None = None
_lock = asyncio.Lock()


async def get_catalog() -> Catalog:
    """The process-wide catalog, built off the event loop on first use."""
    global _catalog
    if _catalog is None:
        async with _lock:
            if _catalog is None:
                _catalog = await asyncio.to_thread(build_catalog)
    return _catalog


def _cacheable(result: dict[str, Any]) -> dict[str, Any]:
    return {"resultType": "complete", **result, "ttlMs": TTL_MS, "cacheScope": "public"}


def list_skills(catalog: Catalog) -> dict[str, Any]:
    """``skills/list`` result: every skill on one page (the catalog is small)."""
    return _cacheable({"skills": list(catalog.skills.values())})


def get_skill(catalog: Catalog, uri: str) -> dict[str, Any]:
    """``skills/get`` result for a SKILL.md URI."""
    if uri not in catalog.skills:
        raise SkillNotFound(uri)
    return _cacheable({"skill": catalog.skills[uri]})


def list_resources(catalog: Catalog) -> dict[str, Any]:
    """``resources/list`` result: every served skill file."""
    resources = [
        {"uri": f.uri, "name": f.uri.removeprefix("skill://"), "mimeType": f.mime, "size": len(f.data)}
        for f in catalog.files.values()
    ]
    return {"resources": resources}


def read_resource(catalog: Catalog, uri: str) -> dict[str, Any]:
    """``resources/read`` result: text when the bytes are UTF-8, base64 blob otherwise."""
    entry = catalog.files.get(uri)
    if entry is None:
        raise SkillNotFound(uri)
    content: dict[str, Any] = {"uri": uri, "mimeType": entry.mime}
    try:
        content["text"] = entry.data.decode("utf-8")
    except UnicodeDecodeError:
        content["blob"] = base64.b64encode(entry.data).decode("ascii")
    return _cacheable({"contents": [content]})
