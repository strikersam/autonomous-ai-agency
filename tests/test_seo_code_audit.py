"""The source-code half of an audit (services/seo_code_audit.py)."""
from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest

from models.seo_audit import SeoAuditReport, SeoAuditRequest
from services import seo_code_audit as code
from services.seo_audit import SeoAuditEngine

_AsyncClient = httpx.AsyncClient


async def _live(html: str = "<html><head></head><body><img src='/a.png'></body></html>") -> SeoAuditReport:
    def site(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, html=html) if request.url.path == "/" else httpx.Response(404)

    return await SeoAuditEngine(transport=httpx.MockTransport(site)).run(
        SeoAuditRequest(website_url="https://acme.example/", max_pages=2), company_id="c", audit_id="a")


def _write(root, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")


def _found(audit: code.CodeAudit) -> set[tuple[str, str, int]]:
    return {(f.check_code, f.file, f.line) for f in audit.findings}


@pytest.mark.asyncio
async def test_findings_name_the_file_and_line(tmp_path):
    _write(tmp_path, {
        "index.html": "<!doctype html>\n<html>\n<head></head>\n<body>\n<div id=\"root\"></div>\n</body></html>",
        "src/Hero.jsx": "export const H = () => (\n  <img\n    onLoad={() => a > b}\n    src=\"http://x.example/a.png\"\n  />\n);\n"
                        "const L = <a target=\"_blank\" href=\"https://x.example\">x</a>;",
        "public/llms.txt": "# Acme", "vercel.json": '{"key": "X-Robots-Tag",\n "value": "noindex"}',
    })
    audit = code.scan(tmp_path, "a/b", await _live())
    assert _found(audit) == {
        ("validation_missing_lang", "index.html", 2), ("title_missing", "index.html", 2),
        ("code_client_only_rendering", "index.html", 5),
        ("image_missing_alt_attribute", "src/Hero.jsx", 2), ("security_mixed_content", "src/Hero.jsx", 2),
        ("security_unsafe_cross_origin_links", "src/Hero.jsx", 7),
        ("directive_noindex", "vercel.json", 1), ("code_file_not_served", "public/llms.txt", 0),
    }
    seen = {f.check_code for f in audit.findings if f.seen_live}
    assert "image_missing_alt_attribute" in seen and "directive_noindex" not in seen
    assert [f.priority for f in audit.findings] == sorted(
        (f.priority for f in audit.findings), key=["high", "medium", "low"].index)


@pytest.mark.asyncio
async def test_correct_or_unshipped_code_is_not_reported(tmp_path):
    _write(tmp_path, {
        "src/Ok.jsx": "// shown as <img src>\n{/* <img src='x'> */}\n<input accept=\"image/*\" />\n<img alt=\"\" src={x} />\n"
                      "<img {...props} />\n<a target=\"_blank\" rel={rel} href={u}>x</a>\n<Image src={x} />",
        "src/Ok.vue": "<img :alt=\"text\" src=\"/a.png\">", "src/Ok.test.jsx": "<img src='x'>",
        "tests/page.html": "<html><body><img src='x'></body></html>", "node_modules/x/a.html": "<img src='x'>",
        "package.json": '{"dependencies": {"next": "15"}}',
        "app.html": "<html lang='en'><title>x</title><body><div id='app'></div></body></html>",
    })
    assert _found(code.scan(tmp_path, "a/b", await _live())) == set()


def test_code_after_a_wildcard_attribute_is_still_read():
    text = "<input accept=\"image/*\" />\n<img src='x'> {/* note */}"
    assert "<img src='x'>" in code._without_comments(text)


@pytest.mark.parametrize("line", ["/*\n", "<!--", "<img ", "<a target=\"_blank\" ", "{/*"])
def test_a_hostile_file_is_read_quickly(line):
    text = (line * 200_000)[:code._MAX_BYTES]
    start = time.monotonic()
    list(code._tag_problems(code._without_comments(text)))
    assert time.monotonic() - start < 5


@pytest.mark.asyncio
async def test_patches_never_guess_an_address(tmp_path):
    _write(tmp_path, {"site/index.html": "<html><head></head><body><img src='/team-photo.png'></body></html>"})
    audit = code.scan(tmp_path, "a/b", await _live())
    text = "\n".join(p.diff for p in audit.patches)
    assert 'alt="Team photo"' in text and "Content-Security-Policy" in text
    assert "canonical" not in text and "og:" not in text and "sitemap" not in text
    assert "<html><head>" in (tmp_path / "site/index.html").read_text()  # nothing was written


@pytest.mark.parametrize("url", ["https://github.com/a/..", "https://github.com/-a/b", "http://github.com/a/b",
                                 "https://github.com.evil.example/a/b", "https://github.com/a/b?x=1", "file:///etc"])
def test_only_github_repositories_are_accepted(url):
    with pytest.raises(ValueError):
        code.parse_repo(url)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply, message", [
    (httpx.Response(404), "not found"), (httpx.Response(200, json={"private": True}), "Private"),
    (httpx.Response(200, json={"size": 900_000}), "larger"), (httpx.Response(403), "refused"),
])
async def test_repositories_we_cannot_read_are_refused(monkeypatch, reply, message):
    monkeypatch.setattr(code.httpx, "AsyncClient", lambda **kw: _AsyncClient(
        **{"transport": httpx.MockTransport(lambda request: reply), **kw}))
    with pytest.raises(code.CodeAuditError, match=message):
        await code.audit_repository("https://github.com/a/b", await _live())


@pytest.mark.asyncio
async def test_the_clone_gets_no_secrets_and_is_deleted(monkeypatch, tmp_path):
    seen = {}
    real = code._run

    async def public(repo):
        return None

    async def run(*args, env, **kwargs):
        if args[0] != "git":  # the reading process is real, and gets no secrets either
            assert "GH_PAT" not in env
            return await real(*args, env=env, **kwargs)
        seen.update(args=args, env=env)
        _write(Path(args[-1]), {"index.html": "<p>\n<img src='x'>"})
        return 0, b"", b""

    monkeypatch.setenv("GH_PAT", "not-a-real-token")
    monkeypatch.setattr(code, "_require_small_public", public)
    monkeypatch.setattr(code, "_run", run)
    audit = await code.audit_repository("https://github.com/a/b", await _live())
    assert _found(audit) == {("image_missing_alt_attribute", "index.html", 2)}
    assert "not-a-real-token" not in str(seen) and "core.symlinks=false" in seen["args"]
    assert not Path(seen["args"][-1]).exists()


@pytest.mark.asyncio
async def test_reading_that_takes_too_long_is_stopped(monkeypatch, tmp_path):
    monkeypatch.setattr(code, "_READ_TIMEOUT_S", 0.05)
    with pytest.raises(code.CodeAuditError, match="too long"):
        await code._read(tmp_path, "a/b", await _live())
