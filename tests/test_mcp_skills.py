"""MCP Skills extension on the MCP server: skills/list, skills/get, resources/*."""
from __future__ import annotations

import base64
import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import mcp_server.server as server
import mcp_server.skills as skills

TOKEN = "test-mcp-token"


def _write(path: Path, data: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data, encoding="utf-8")


@pytest.fixture
def skills_root(tmp_path: Path) -> Path:
    root = tmp_path / "skills"
    _write(root / "demo" / "SKILL.md", "---\nname: demo\ndescription: Demo skill\n---\n# Demo\n")
    _write(root / "demo" / "references" / "guide.md", "guide\n")
    _write(root / "demo" / "assets" / "logo.bin", b"\xff\x00\xfe")
    _write(root / "demo" / ".hidden", "secret\n")
    _write(root / "wrong" / "SKILL.md", "---\nname: other\ndescription: Mismatch\n---\n")
    _write(root / "nodesc" / "SKILL.md", "---\nname: nodesc\n---\n")
    (root / "demo" / "link.md").symlink_to(tmp_path / "outside.md")
    _write(tmp_path / "outside.md", "outside the tree\n")
    return root


@pytest.fixture
def client(skills_root: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(skills, "_catalog", skills.build_catalog(skills_root))
    monkeypatch.setattr(server, "_SECRET_TOKEN", TOKEN)
    with TestClient(server.app, client=("127.0.0.1", 50000), headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        yield c


def _rpc(client: TestClient, method: str, params: dict | None = None) -> dict:
    resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    assert resp.status_code == 200
    return resp.json()


def test_initialize_advertises_extension(client):
    caps = _rpc(client, "initialize")["result"]["capabilities"]
    assert caps["extensions"] == {"io.modelcontextprotocol/skills": {}}
    assert "resources" in caps and "tools" in caps


def test_initialize_omits_extension_without_skills(client, monkeypatch, tmp_path):
    monkeypatch.setattr(skills, "_catalog", skills.build_catalog(tmp_path / "absent"))
    caps = _rpc(client, "initialize")["result"]["capabilities"]
    assert "extensions" not in caps and "resources" not in caps


def test_skills_list_only_valid_skills_with_digests(client, skills_root):
    result = _rpc(client, "skills/list")["result"]
    assert result["resultType"] == "complete" and result["ttlMs"] > 0
    assert [s["uri"] for s in result["skills"]] == ["skill://demo/SKILL.md"]
    skill = result["skills"][0]
    assert skill["frontmatter"] == {"name": "demo", "description": "Demo skill"}
    uris = {r["uri"] for r in skill["resources"]}
    # Hidden files and symlinks are never served.
    assert uris == {"skill://demo/SKILL.md", "skill://demo/references/guide.md", "skill://demo/assets/logo.bin"}
    for res in skill["resources"]:
        data = (skills_root / "demo" / res["uri"].removeprefix("skill://demo/")).read_bytes()
        assert res["digest"] == "sha256:" + hashlib.sha256(data).hexdigest()
        assert res["size"] == len(data)


def test_skills_get_and_unknown(client):
    result = _rpc(client, "skills/get", {"uri": "skill://demo/SKILL.md"})["result"]
    assert result["skill"]["uri"] == "skill://demo/SKILL.md"
    assert _rpc(client, "skills/get", {"uri": "skill://nope/SKILL.md"})["error"]["code"] == -32602


def test_resources_read_text_and_blob(client):
    text = _rpc(client, "resources/read", {"uri": "skill://demo/SKILL.md"})["result"]["contents"][0]
    assert text["mimeType"] == "text/markdown" and text["text"].startswith("---\nname: demo")
    blob = _rpc(client, "resources/read", {"uri": "skill://demo/assets/logo.bin"})["result"]["contents"][0]
    assert base64.b64decode(blob["blob"]) == b"\xff\x00\xfe"


@pytest.mark.parametrize("uri", [
    "skill://demo/../wrong/SKILL.md", "skill://demo/.hidden", "skill://demo/link.md", "file:///etc/passwd",
])
def test_resources_read_refuses_unindexed(client, uri):
    assert _rpc(client, "resources/read", {"uri": uri})["error"]["code"] == -32602


def test_resources_list_matches_skill_files(client):
    uris = {r["uri"] for r in _rpc(client, "resources/list")["result"]["resources"]}
    assert "skill://demo/references/guide.md" in uris and len(uris) == 3


def test_skills_require_auth(skills_root, monkeypatch):
    monkeypatch.setattr(skills, "_catalog", skills.build_catalog(skills_root))
    monkeypatch.setattr(server, "_SECRET_TOKEN", TOKEN)
    resp = TestClient(server.app, client=("127.0.0.1", 50000)).post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "skills/list"})
    assert resp.status_code == 401


def test_repo_skills_all_served():
    catalog = skills.build_catalog()
    on_disk = {p.parent.name for p in skills.SKILLS_ROOT.glob("*/SKILL.md")}
    assert {u.split("/")[2] for u in catalog.skills} == on_disk
    assert "skill://icm-architect/SKILL.md" in catalog.skills


@pytest.mark.parametrize("params", [None, [], "x"])
def test_non_object_params_get_invalid_params_not_500(client, params):
    resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": params})
    assert resp.status_code == 200
    assert resp.json()["error"]["code"] == -32602
