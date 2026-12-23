"""Agents cannot read or change the host's secrets, whichever file tool they use.

2026-12-23: Altare keeps ``.altare/env``, every secret of the deployment, inside
the app directory, and the chat agent's workspace is that directory.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import signal
from pathlib import Path
from typing import Any

import pytest

from agent.loop import AgentRunner
from agent.tools import WorkspaceTools
from runtimes.adapters.internal_agent import InternalAgentAdapter
from runtimes.base import RuntimeExecutionError
from services.e2b_sandbox import _contained_host_path

SECRET = "hunter2"


@pytest.fixture
def app(tmp_path: Path) -> Path:
    root = tmp_path / "app"
    (root / ".altare").mkdir(parents=True)
    (root / ".altare" / "env").write_text(f"ADMIN_PASSWORD={SECRET}")
    (root / ".env").write_text(f"def key(): {SECRET}")
    (root / "keys.json").write_text(SECRET)
    (root / "main.py").write_text("x = 1")
    (root / "link.txt").symlink_to(root / ".altare" / "env")
    (tmp_path / "outside.txt").write_text(SECRET)
    os.mkfifo(root / "log.fifo")
    return root


PROTECTED = [".altare/env", ".env", "keys.json", "link.txt", "log.fifo", ".altare/../.altare/env", ".altare"]


@pytest.mark.parametrize("path", PROTECTED)
def test_no_tool_opens_a_protected_file(app: Path, path: str) -> None:
    tools = WorkspaceTools(app)
    calls = [
        lambda: tools.read_file(path), lambda: tools.head_file(path), lambda: tools.list_files(path),
        lambda: tools.write_file(path, "x"), lambda: tools.apply_diff(path, "x"),
        lambda: tools.edit_file(path, "nope", "x"),
    ]
    for call in calls:
        with pytest.raises(ValueError, match="protected"):
            call()
    assert SECRET in (app / ".altare" / "env").read_text()


def test_listing_search_and_context_leave_secrets_out(app: Path) -> None:
    tools = WorkspaceTools(app)
    assert [f for f in tools.list_files() if not f.startswith(".Codex")] == ["main.py"]
    assert tools.search_code(SECRET) == [] and tools.file_index(".altare") == []
    targets = [*PROTECTED, "../outside.txt", "key:.env", ".altare/*", "main.py"]
    context = tools.get_context(targets)
    assert SECRET not in context and "x = 1" in context


def test_ordinary_files_and_a_new_env_file_still_work(app: Path) -> None:
    tools = WorkspaceTools(app)
    (app / ".env").unlink()
    assert tools.write_file(".env", "A=1")["bytes"] == 3
    tools.write_file(".env.example", "A=")
    assert tools.read_file(".env.example") == "A="
    assert tools.edit_file("main.py", "x = 1", "x = 2")["error"] == ""


def test_a_sandbox_cannot_overwrite_a_protected_file(app: Path) -> None:
    root = os.path.realpath(app)
    assert _contained_host_path(root, ".altare/env") is None
    assert _contained_host_path(root, "main.py") == os.path.join(root, "main.py")


def test_a_failed_copy_stops_the_task(app: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def full_disk(*_a: object, **_k: object) -> None:
        raise shutil.Error([(str(app / "main.py"), "dst", "No space left on device")])
    monkeypatch.setattr(shutil, "copytree", full_disk)
    with pytest.raises(RuntimeExecutionError, match="private copy"):
        InternalAgentAdapter._create_worktree(str(app), "t")


def test_a_file_deleted_during_the_copy_does_not_stop_the_task(app: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = shutil.copytree

    def raced(*args: object, **kwargs: object) -> None:
        real(*args, **kwargs)
        raise shutil.Error([(str(app / "rotated.log"), "dst", "No such file or directory")])
    monkeypatch.setattr(shutil, "copytree", raced)
    path, tmp = InternalAgentAdapter._create_worktree(str(app), "t")
    assert tmp is not None and (Path(path) / "main.py").exists()
    tmp.cleanup()


@pytest.mark.parametrize("path", ["log.fifo/", "log.fifo/.", "nowhere/../log.fifo", "pipe.txt"])
def test_a_pipe_never_blocks_however_it_is_named(app: Path, path: str) -> None:
    (app / "pipe.txt").symlink_to(app / "log.fifo")
    tools = WorkspaceTools(app)
    signal.alarm(10)  # a blocked read would hang the suite
    try:
        for call in (tools.read_file, tools.head_file, lambda p: tools.write_file(p, "x")):
            with pytest.raises(ValueError, match="protected"):
                call(path)
        assert tools.search_code("x = 1") and tools.file_index("pipe.txt") == []
    finally:
        signal.alarm(0)


def _run_step(app: Path, monkeypatch: pytest.MonkeyPatch, target: str, reply: str) -> tuple[dict[str, Any], list[str]]:
    prompts: list[str] = []

    async def pick(_self: object, _model: str, _messages: list, role: str | None = None) -> dict[str, Any]:
        return {"tool": "finish", "args": {"reason": "done"}}

    async def generate(_self: object, _model: str, messages: list, **_k: object) -> str:
        prompts.append(str(messages))
        return reply
    monkeypatch.setattr(AgentRunner, "_chat_json", pick)
    monkeypatch.setattr(AgentRunner, "_chat_text", generate)
    runner = AgentRunner(ollama_base="http://localhost:11434", workspace_root=app)
    step = {"id": 1, "description": "edit", "files": [target], "type": "edit"}
    return asyncio.run(runner._execute_step(goal="g", step=step, requested_model=None)), prompts


def test_a_plan_that_names_a_protected_file_fails_the_step_not_the_run(
    app: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, prompts = _run_step(app, monkeypatch, "keys.json", "unused")
    assert result["status"] == "failed" and "protected" in result["issues"][0]
    assert prompts == [] and (app / "keys.json").read_text() == SECRET


def test_a_reply_that_names_a_protected_file_fails_the_step(app: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result, _ = _run_step(app, monkeypatch, "main.py", "FILE: .env\nACTION: replace\n```text\nA=1\n```")
    assert result["status"] == "failed" and "protected" in result["issues"][0]
    assert SECRET in (app / ".env").read_text()


def test_the_dashboard_answers_403_for_a_protected_file(app: Path) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from webui.router import register_webui

    api = FastAPI()
    workspaces: Any = type("M", (), {"tools_for": lambda _self, _id: WorkspaceTools(app)})()
    providers: Any = None
    register_webui(api, providers=providers, workspaces=workspaces, admin_enabled=False,
                   verify_user=lambda: "u", get_admin_identity=lambda: "a")
    client = TestClient(api)
    base = "/ui/api/workspaces/w/file"
    assert client.get(base, params={"path": ".altare/env"}).status_code == 403
    assert client.get(base + "s", params={"path": ".altare"}).status_code == 403
    assert client.get(base, params={"path": "main.py"}).json()["content"] == "x = 1"
