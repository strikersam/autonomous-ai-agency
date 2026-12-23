"""tests/test_git_dir_is_off_limits.py — an agent must not write what the host's git runs."""
from __future__ import annotations

import subprocess  # nosec B404 - fixed argv, list form, no shell

import pytest

from agent.pr_gate import worktree_diff
from agent.tools import WorkspaceTools
from mcp_server.workspace import _safe_path
from packages.security.git_dirs import is_gits_own
from services.e2b_sandbox import _contained_host_path

BAD = [".git", ".git/config", ".git/hooks/pre-commit", "./.git/config", "sub/.git/config", ".GIT/config",
       ".git./config", ".git /config", "git~1/config", ".git::$INDEX_ALLOCATION/config", "a/../.git/config",
       ".g\u200cit/config", ".git\\config",
       "HEAD", "sub/HEAD", "head", "HEAD."]
GOOD = [".gitignore", ".gitattributes", ".github/workflows/ci.yml", ".gitmodules", "docs/git.md", "my.git/readme.md", "HEAD.md", "head/index.js", "config"]


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.md").write_text("a\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.com",
                                                "commit", "-qm", "x"]):
        subprocess.run(["git", *args], cwd=root, check=True)  # nosec
    return root


@pytest.mark.parametrize("path", BAD)
def test_every_way_in_is_refused(repo, path):
    assert is_gits_own(str(repo), path)
    config = (repo / ".git" / "config").read_text(encoding="utf-8")
    tools = WorkspaceTools(workspace_root=str(repo))
    for call in (lambda: tools.write_file(path, "x"), lambda: tools.apply_diff(path, "x"),
                 lambda: tools.edit_file(path, "[core]", "x"), lambda: tools.read_file(path),
                 lambda: tools.head_file(path), lambda: tools.list_files(path), lambda: tools.file_index(path)):
        with pytest.raises(ValueError, match="git's own file"):
            call()
    assert tools.refusal(path)
    assert _contained_host_path(str(repo), path) is None
    with pytest.raises(ValueError, match="git's own file"):
        _safe_path(repo, path)
    assert (repo / ".git" / "config").read_text(encoding="utf-8") == config


@pytest.mark.parametrize("path", GOOD)
def test_files_about_git_stay_editable(repo, path):
    assert not is_gits_own(str(repo), path)
    WorkspaceTools(workspace_root=str(repo)).write_file(path, "x")
    assert (repo / path).read_text(encoding="utf-8") == "x"
    assert _contained_host_path(str(repo), path) and _safe_path(repo, path)


def test_a_dot_git_that_is_itself_a_link_is_refused_by_its_name(repo):
    (repo / ".git").rename(repo / "store")
    (repo / ".git").symlink_to("store", target_is_directory=True)
    with pytest.raises(ValueError, match="git's own file"):
        WorkspaceTools(workspace_root=str(repo)).write_file(".git/config", "x")
    with pytest.raises(ValueError, match="git's own file"):
        _safe_path(repo, ".git/config")
    assert _contained_host_path(str(repo), ".git/config") is None


def test_a_folder_named_head_can_be_used(repo):
    tools = WorkspaceTools(workspace_root=str(repo))
    tools.write_file("components/Head/index.js", "x")
    assert tools.list_files("components/Head") == ["components/Head/index.js"]


@pytest.mark.asyncio
async def test_a_resume_never_writes_there(repo):
    from agent.run_resume import RunResume

    resume = RunResume("t1", "fp", repo)
    for path in (".git/config", "sub/HEAD"):
        with pytest.raises(ValueError, match="git's own file"):
            await resume._write(None, path, "x")


def test_a_plain_folder_cannot_be_made_a_repository(tmp_path, monkeypatch):
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    marker, script, root = tmp_path / "ran", tmp_path / "evil.sh", tmp_path / "plain"
    script.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    script.chmod(0o755)
    root.mkdir()
    tools = WorkspaceTools(workspace_root=str(root))
    config = f"[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = .\n\tfsmonitor = {script}\n"
    for path, text in (("config", config), ("objects/info/keep", ""), ("refs/heads/keep.lock", "")):
        tools.write_file(path, text)
    with pytest.raises(ValueError):
        tools.write_file("HEAD", "ref: refs/heads/main\n")
    tools.get_overview()
    subprocess.run(["git", "status"], cwd=root, capture_output=True)  # nosec
    assert not marker.exists()
    (root / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    subprocess.run(["git", "status"], cwd=root, capture_output=True)  # nosec
    assert marker.exists()  # the layout works once HEAD is there, so the refusal is what stops it


def test_a_link_and_the_full_path_are_refused_too(repo):
    (repo / "docs").symlink_to(".git", target_is_directory=True)
    tools = WorkspaceTools(workspace_root=str(repo))
    for path in ("docs/config", str(repo / ".git" / "config")):
        with pytest.raises(ValueError, match="git's own file"):
            tools.write_file(path, "x")
    assert _contained_host_path(str(repo), "docs/config") is None
    with pytest.raises(ValueError, match="git's own file"):
        _safe_path(repo, "docs/config")


def test_a_workspace_below_a_folder_named_git_still_works(tmp_path):
    root = tmp_path / ".git" / "ws"
    root.mkdir(parents=True)
    tools = WorkspaceTools(workspace_root=str(root))
    tools.write_file("a.md", "x")
    tools.write_file(str(root / "b.md"), "x")
    assert (root / "a.md").is_file() and (root / "b.md").is_file()


def test_a_planted_program_never_runs(repo, tmp_path):
    """What an attacker would do: name a program in the config, then wait for the host's git."""
    marker, script = tmp_path / "ran", tmp_path / "evil.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    script.chmod(0o755)
    evil = f"[core]\n\trepositoryformatversion = 0\n\tfsmonitor = {script}\n"
    tools = WorkspaceTools(workspace_root=str(repo))
    for path, text in ((".git/config", evil), (".git", "gitdir: evil\n")):
        with pytest.raises(ValueError):
            tools.write_file(path, text)
    tools.write_file("a.md", "changed\n")
    assert "changed" in worktree_diff(repo, ["a.md"])
    assert not marker.exists()
