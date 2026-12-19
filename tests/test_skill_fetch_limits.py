from __future__ import annotations

import asyncio
import base64
import logging

import httpx
import pytest

import agent.skill_fetch_limits as limits
from agent.skill_registry import SkillRegistry

REG = {"id": "ext", "owner": "someone", "repo": "skills"}
NORMAL = "---\nname: demo\n---\nDeploys a Python service to Kubernetes.\n"


def _registry(tmp_path) -> SkillRegistry:
    return SkillRegistry(local_skills_dir=tmp_path)


def _run(coro_factory, handler):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await coro_factory(client)
    return asyncio.run(go())


def _contents(text: str) -> dict:
    raw = text.encode()
    return {"size": len(raw), "content": base64.b64encode(raw).decode()}


def _nested(reg: SkillRegistry, body: str):
    return _run(
        lambda c: reg._fetch_nested_skill_file(c, REG, "ops/demo/SKILL.md", "main"),
        lambda req: httpx.Response(200, text=body),
    )


def _flat(reg: SkillRegistry, body: str):
    entry = {"name": "demo.md", "path": "demo.md", "html_url": "https://x"}
    return _run(
        lambda c: reg._fetch_flat_skill_file(c, REG, entry),
        lambda req: httpx.Response(200, json=_contents(body)),
    )


def _dir(reg: SkillRegistry, body: str):
    entry = {"name": "demo", "path": "demo", "html_url": "https://x"}
    return _run(
        lambda c: reg._fetch_skill_file(c, REG, entry, "SKILL.md"),
        lambda req: httpx.Response(200, json=_contents(body)),
    )


FETCHERS = [_nested, _flat, _dir]


@pytest.mark.parametrize("fetch", FETCHERS)
def test_normal_skill_is_indexed(tmp_path, fetch) -> None:
    skill = fetch(_registry(tmp_path), NORMAL)
    assert skill is not None and "Kubernetes" in skill.raw_content


@pytest.mark.parametrize("fetch", FETCHERS)
def test_oversized_body_is_skipped_with_a_warning(tmp_path, fetch, monkeypatch, caplog) -> None:
    monkeypatch.setattr(limits, "MAX_SKILL_BYTES", 100)
    with caplog.at_level(logging.WARNING, logger="qwen-proxy"):
        assert fetch(_registry(tmp_path), NORMAL + "x" * 200) is None
    assert any("ext" in r.message and "demo" in r.message for r in caplog.records)


@pytest.mark.parametrize("fetch", FETCHERS)
def test_oversized_frontmatter_is_skipped(tmp_path, fetch, monkeypatch, caplog) -> None:
    monkeypatch.setattr(limits, "MAX_FRONTMATTER_BYTES", 50)
    body = "---\n" + "k: v\n" * 30 + "---\nBody text.\n"
    with caplog.at_level(logging.WARNING, logger="qwen-proxy"):
        assert fetch(_registry(tmp_path), body) is None
    assert any("frontmatter" in r.message for r in caplog.records)


def test_streamed_body_stops_reading_past_the_cap(monkeypatch) -> None:
    monkeypatch.setattr(limits, "MAX_SKILL_BYTES", 10)
    read: list[int] = []

    async def chunks():
        for _ in range(100):
            read.append(1)
            yield b"x" * 8

    def handler(req):
        return httpx.Response(200, stream=_Stream(chunks()))

    with pytest.raises(limits.SkillTooLarge):
        _run(lambda c: limits.get_capped_text(c, "https://raw.example/x"), handler)
    assert len(read) < 100


class _Stream(httpx.AsyncByteStream):
    def __init__(self, gen) -> None:
        self._gen = gen

    async def __aiter__(self):
        async for chunk in self._gen:
            yield chunk


def test_declared_contents_size_is_checked_before_decoding(monkeypatch) -> None:
    monkeypatch.setattr(limits, "MAX_SKILL_BYTES", 10)
    with pytest.raises(limits.SkillTooLarge):
        limits.decode_contents_api({"size": 11, "content": "not base64 at all !!"})
