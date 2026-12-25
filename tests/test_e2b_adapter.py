"""tests/test_e2b_adapter.py — E2BAdapter behaviour, mocked at the SDK seam.

Covers:
  * health_check unavailable without a key (operator kill-switch).
  * health_check unavailable when the SDK is missing.
  * required_dependencies declares E2B_API_KEY as a required env dep.
  * execute() happy path: opens sandbox, runs AgentRunner, returns TaskResult.
  * execute() with repo_url clones into the sandbox.
  * execute() in-sandbox pytest verifier retries on failure.
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any

import pytest

from runtimes.adapters.e2b import E2BAdapter
from runtimes.base import RuntimeExecutionError, TaskSpec
from services import e2b_config


@pytest.fixture(autouse=True)
def _clean_e2b_env(monkeypatch):
    for k in ("E2B_API_KEY", "E2B_ENABLED", "RUNTIME_E2B_ENABLED",
              "E2B_TEMPLATE", "E2B_TIMEOUT_SEC", "E2B_SANDBOX_METADATA",
              "AGENT_SANDBOX_MODE", "GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    yield


# ── health_check ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_health_unavailable_without_key(monkeypatch):
    """No E2B_API_KEY → health_check reports unavailable."""
    monkeypatch.delenv("E2B_API_KEY", raising=False)
    adapter = E2BAdapter()
    health = await adapter.health_check()
    assert health.available is False
    assert health.runtime_id == "e2b"
    assert "not set" in (health.error or "").lower() or "e2b_api_key" in (health.error or "").lower()


@pytest.mark.asyncio
async def test_health_unavailable_with_kill_switch(monkeypatch):
    """E2B_ENABLED=false wins over a present key."""
    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_abc123")
    monkeypatch.setenv("E2B_ENABLED", "true")
    monkeypatch.setenv("E2B_ENABLED", "false")
    adapter = E2BAdapter()
    health = await adapter.health_check()
    assert health.available is False


@pytest.mark.asyncio
async def test_health_unavailable_when_sdk_missing(monkeypatch):
    """Key present but SDK missing → unavailable with a clear error."""
    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_abc123")
    monkeypatch.setenv("E2B_ENABLED", "true")
    # Patch in BOTH the config module and the adapter module (the adapter
    # imports the function directly into its own namespace via `from ... import`).
    monkeypatch.setattr(e2b_config, "is_e2b_sdk_importable", lambda: False)
    from runtimes.adapters import e2b as _e2b_adapter_mod
    monkeypatch.setattr(_e2b_adapter_mod, "is_e2b_sdk_importable", lambda: False)
    adapter = E2BAdapter()
    health = await adapter.health_check()
    assert health.available is False
    assert "sdk" in (health.error or "").lower() or "install" in (health.error or "").lower()


@pytest.mark.asyncio
async def test_health_available_when_configured(monkeypatch):
    """Key present + SDK importable → available with template/timeout details.

    Mirrors the SDK-missing test two above: monkeypatch both
    ``services.e2b_config.is_e2b_sdk_importable`` (the canonical reader) AND
    ``runtimes.adapters.e2b.is_e2b_sdk_importable`` (the adapter module's
    own `from … import` binding) so the health_check stays hermetic on dev
    boxes that lack the e2b-code-interpreter SDK. Render still has it from
    requirements.txt — this test only validates the adapter's branch logic.
    """
    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_abc123")
    monkeypatch.setenv("E2B_ENABLED", "true")
    monkeypatch.setattr(e2b_config, "is_e2b_sdk_importable", lambda: True)
    from runtimes.adapters import e2b as _e2b_adapter_mod
    monkeypatch.setattr(_e2b_adapter_mod, "is_e2b_sdk_importable", lambda: True)
    adapter = E2BAdapter()
    health = await adapter.health_check()
    assert health.available is True
    assert health.details.get("template") == "base"
    assert health.details.get("timeout_sec") == 660


# ── required_dependencies ────────────────────────────────────────────────


def test_required_dependencies_declares_api_key():
    """The preflight readiness report must surface E2B_API_KEY as required env."""
    adapter = E2BAdapter()
    deps = adapter.required_dependencies()
    assert any(d.name == "E2B_API_KEY" and d.kind == "env" for d in deps)
    api_key_dep = next(d for d in deps if d.name == "E2B_API_KEY")
    assert api_key_dep.required is True
    assert api_key_dep.config_var == "E2B_API_KEY"
    assert api_key_dep.install_hint and "e2b.dev" in api_key_dep.install_hint


# ── Adapter metadata ──────────────────────────────────────────────────────


def test_adapter_metadata():
    """Class-level metadata is set correctly for the router."""
    assert E2BAdapter.RUNTIME_ID == "e2b"
    from runtimes.base import RuntimeTier
    assert E2BAdapter.TIER == RuntimeTier.FIRST_CLASS
    # Must declare the capabilities listed in the integration plan
    from runtimes.base import RuntimeCapability as RC
    for cap in (RC.SHELL_EXEC, RC.REPO_EDITING, RC.GIT_OPERATIONS,
                RC.FILE_READ_WRITE, RC.CODE_GENERATION, RC.CODE_REVIEW,
                RC.MULTI_FILE_EDIT, RC.AUTONOMOUS_LOOP):
        assert cap in E2BAdapter.CAPABILITIES


# ── execute() — mocked AgentRunner + sandbox ─────────────────────────────


class _FakeCommandResult:
    def __init__(self, stdout: str = "", stderr: str = "", exit_code: int = 0):
        self.stdout = stdout
        self.stderr = stderr
        self.exit_code = exit_code
        self.returncode = exit_code


class _FakeFiles:
    def __init__(self):
        self.written: dict[str, str] = {}

    async def write(self, path: str, content: str) -> None:
        self.written[path] = content

    async def read(self, path: str) -> str:
        raise FileNotFoundError(path)


class _FakeCommands:
    def __init__(self):
        self.run_log: list[tuple[str, int]] = []
        self._results: dict[str, _FakeCommandResult] = {}
        self._default = _FakeCommandResult()

    def set_result(self, cmd_substr: str, result: _FakeCommandResult) -> None:
        self._results[cmd_substr] = result

    async def run(self, cmd: str, timeout: int = 60) -> _FakeCommandResult:
        self.run_log.append((cmd, timeout))
        for substr, result in self._results.items():
            if substr in cmd:
                return result
        return self._default


class _FakeSandbox:
    def __init__(self):
        self.files = _FakeFiles()
        self.commands = _FakeCommands()
        self.killed = False

    async def kill(self) -> None:
        self.killed = True


class _FakeAsyncSandboxClass:
    last_created: list[dict[str, Any]] = []
    next_sandbox: _FakeSandbox | None = None
    raise_on_create: Exception | None = None
    # When set, every create() returns a new sandbox, recorded here, so a test
    # can tell the adapter's own session from the one attached to the runner.
    fresh: bool = False
    created: list[_FakeSandbox] = []

    @classmethod
    async def create(cls, **kwargs: Any) -> _FakeSandbox:
        cls.last_created.append(kwargs)
        if cls.raise_on_create is not None:
            raise cls.raise_on_create
        if cls.fresh:
            sandbox = _FakeSandbox()
            cls.created.append(sandbox)
            return sandbox
        if cls.next_sandbox is None:
            cls.next_sandbox = _FakeSandbox()
        return cls.next_sandbox


@pytest.fixture
def patched_async_sandbox(monkeypatch):
    _FakeAsyncSandboxClass.last_created = []
    _FakeAsyncSandboxClass.next_sandbox = None
    _FakeAsyncSandboxClass.raise_on_create = None
    _FakeAsyncSandboxClass.fresh = False
    _FakeAsyncSandboxClass.created = []
    import e2b_code_interpreter as _sdk
    monkeypatch.setattr(_sdk, "AsyncSandbox", _FakeAsyncSandboxClass)
    return _FakeAsyncSandboxClass


@pytest.fixture
def patched_agent_runner(monkeypatch):
    """Patch AgentRunner inside runtimes.adapters.e2b so execute() can run
    without invoking the real LLM/agent loop. The fake runner records the
    instruction + returns a controlled result dict."""
    captured: dict[str, Any] = {}

    class _FakeRunner:
        def __init__(self, **kwargs: Any):
            captured["init_kwargs"] = kwargs
            self._mcp = None

        async def run(self, **kwargs: Any):
            captured["run_kwargs"] = kwargs
            # Return a result dict shaped like AgentRunner.run's return value.
            return {
                "steps": [{"status": "applied", "changed_files": ["src/changed.py"]}],
                "report": "Test report: changes applied",
                "summary": "Changes applied",
                "judge": {"verdict": "PASS"},
                "model_used": "test-model",
            }

    # Patch the import path used inside E2BAdapter.execute
    import sys
    fake_module = type(sys)("agent.loop")
    fake_module.AgentRunner = _FakeRunner  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "agent.loop", fake_module)
    return captured, _FakeRunner


@pytest.mark.asyncio
async def test_execute_happy_path(monkeypatch, patched_async_sandbox, patched_agent_runner):
    """execute() opens a sandbox, runs the agent, returns a TaskResult."""
    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_abc123")
    monkeypatch.setenv("E2B_ENABLED", "true")
    captured, _ = patched_agent_runner
    adapter = E2BAdapter()
    spec = TaskSpec(
        task_id="task-1",
        instruction="Add a function",
        task_type="code_generation",
        context={},
    )
    result = await adapter.execute(spec)
    assert result.runtime_id == "e2b"
    assert result.success is True
    assert "Test report" in result.output
    assert result.model_used == "test-model"
    assert result.provider_used == "e2b-sandbox"
    # Verify the runner was constructed
    assert "init_kwargs" in captured
    # Verify the runner.run was called with the instruction
    assert captured["run_kwargs"]["instruction"] == "Add a function"


@pytest.mark.asyncio
async def test_execute_with_repo_url_clones(monkeypatch, patched_async_sandbox, patched_agent_runner):
    """When spec.context['repo_url'] is set, execute() clones it into the sandbox."""
    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_abc123")
    monkeypatch.setenv("E2B_ENABLED", "true")
    _FakeAsyncSandboxClass.next_sandbox = _FakeSandbox()
    # Stub git clone success
    _FakeAsyncSandboxClass.next_sandbox.commands.set_result("git clone", _FakeCommandResult(exit_code=0))
    _FakeAsyncSandboxClass.next_sandbox.commands.set_result("git -C repo remote", _FakeCommandResult(exit_code=0))
    _FakeAsyncSandboxClass.next_sandbox.commands.set_result("git -C repo diff", _FakeCommandResult(stdout="", exit_code=0))
    # Stub in-sandbox pytest to pass (exit code 0)
    _FakeAsyncSandboxClass.next_sandbox.commands.set_result("pytest", _FakeCommandResult(stdout="1 passed", exit_code=0))

    adapter = E2BAdapter()
    spec = TaskSpec(
        task_id="task-2",
        instruction="Fix the bug",
        task_type="repo_editing",
        context={
            "repo_url": "https://github.com/owner/repo",
            "base_branch": "main",
            "github_token": "ghp_test_token",
        },
    )
    result = await adapter.execute(spec)
    assert result.runtime_id == "e2b"
    # Verify clone was called
    clone_cmd = next((c for c, _ in _FakeAsyncSandboxClass.next_sandbox.commands.run_log if " clone " in c), None)
    assert clone_cmd is not None
    assert "ghp_test_token" not in clone_cmd  # git reads it from a file
    # Verify the metadata includes the E2B block
    assert "e2b" in result.metadata
    assert result.metadata["e2b"]["test_passed"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["APPROVED", "BLOCKED"])
async def test_a_blocked_run_is_not_pushed_and_says_why(
        monkeypatch, patched_async_sandbox, patched_agent_runner, verdict):
    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_abc123")
    monkeypatch.setenv("E2B_ENABLED", "true")

    async def run(self, **kwargs):
        return {"steps": [{"status": "applied", "changed_files": ["a.py"]}], "report": "All steps applied fine",
                "judge": {"verdict": verdict, "notes": "Could not be committed."}}

    async def push(session, workdir, target, base, branch):  # tests/test_sandbox_push.py runs the real one
        assert (target.slug, target.token, branch) == ("owner/repo", "ghp_test_token", "e2b-agent/task-9")

    monkeypatch.setattr("services.sandbox_push.push", push)
    monkeypatch.setattr(patched_agent_runner[1], "run", run)
    fake = _FakeAsyncSandboxClass.next_sandbox = _FakeSandbox()
    result = await E2BAdapter().execute(TaskSpec(
        task_id="task-9", instruction="Fix it", task_type="repo_editing",
        context={"repo_url": "https://github.com/owner/repo", "github_token": "ghp_test_token"}))  # nosec B105 - fake
    blocked = verdict == "BLOCKED"
    assert any("checkout -b" in cmd for cmd, _ in fake.commands.run_log) == (not blocked)
    assert (result.metadata["e2b"]["pushed_branch"] is None) == blocked and result.success == (not blocked)
    assert ("Not delivered: Could not be committed." in result.metadata.get("agent_comment", "")) == blocked


@pytest.mark.asyncio
async def test_execute_in_sandbox_pytest_retry(monkeypatch, patched_async_sandbox, patched_agent_runner):
    """When in-sandbox pytest fails, execute() retries once with failure feedback."""
    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_abc123")
    monkeypatch.setenv("E2B_ENABLED", "true")
    fake_sb = _FakeSandbox()
    _FakeAsyncSandboxClass.next_sandbox = fake_sb
    # First pytest call fails, second passes
    call_count = {"n": 0}

    original_run = fake_sb.commands.run

    async def counting_run(cmd: str, timeout: int = 60):
        call_count["n"] += 1
        if "pytest" in cmd:
            if call_count["n"] <= 1:
                return _FakeCommandResult(stdout="FAILED test_foo", exit_code=1)
            return _FakeCommandResult(stdout="1 passed", exit_code=0)
        if " clone " in cmd:
            return _FakeCommandResult(exit_code=0)
        if "git -C repo remote" in cmd:
            return _FakeCommandResult(exit_code=0)
        if "git -C repo diff" in cmd:
            return _FakeCommandResult(stdout="", exit_code=0)
        return _FakeCommandResult()

    fake_sb.commands.run = counting_run  # type: ignore[assignment]

    adapter = E2BAdapter()
    spec = TaskSpec(
        task_id="task-3",
        instruction="Fix the failing test",
        task_type="repo_editing",
        context={
            "repo_url": "https://github.com/owner/repo",
            "base_branch": "main",
        },
    )
    result = await adapter.execute(spec)
    assert result.runtime_id == "e2b"
    # The retry should have produced a test_passed=True after the second pytest run
    assert result.metadata["e2b"]["test_passed"] is True


@pytest.mark.asyncio
async def test_execute_no_key_raises(monkeypatch, patched_async_sandbox):
    """execute() raises RuntimeExecutionError when E2B_API_KEY is not set."""
    monkeypatch.delenv("E2B_API_KEY", raising=False)
    adapter = E2BAdapter()
    spec = TaskSpec(task_id="task-4", instruction="do something", context={})
    with pytest.raises(RuntimeExecutionError):
        await adapter.execute(spec)


@pytest.mark.asyncio
async def test_execute_sandbox_open_failure_raises(monkeypatch, patched_async_sandbox, patched_agent_runner):
    """With TASKS_ONLY_IN_SANDBOX off a failed open raises RuntimeExecutionError (so the
    coordinator can fall back to internal_agent)."""
    monkeypatch.setenv("TASKS_ONLY_IN_SANDBOX", "false")
    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_abc123")
    monkeypatch.setenv("E2B_ENABLED", "true")
    _FakeAsyncSandboxClass.raise_on_create = RuntimeError("quota exceeded")
    adapter = E2BAdapter()
    spec = TaskSpec(task_id="task-5", instruction="do something", context={})
    with pytest.raises(RuntimeExecutionError) as exc_info:
        await adapter.execute(spec)
    assert "sandbox open failed" in str(exc_info.value).lower() or "quota" in str(exc_info.value).lower()


# ── Sandbox lifecycle: closed on every exit (2026-12-13) ─────────────────────
# Production showed "Unclosed client session" errors after tasks: execute()
# never closed the sandbox, so the provider SDK's HTTP client leaked.


def _assert_all_closed(sandbox_cls) -> None:
    # One sandbox per task: a second would take another slot under a cap.
    assert len(sandbox_cls.created) == 1
    assert all(sb.killed for sb in sandbox_cls.created)


def _spec(task_id: str) -> TaskSpec:
    return TaskSpec(task_id=task_id, instruction="Add a function",
                    task_type="code_generation", context={})


@pytest.mark.asyncio
async def test_execute_closes_sandbox_on_success(monkeypatch, patched_async_sandbox, patched_agent_runner):
    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_abc123")
    monkeypatch.setenv("E2B_ENABLED", "true")
    patched_async_sandbox.fresh = True
    result = await E2BAdapter().execute(_spec("task-close-ok"))
    assert result.success is True
    _assert_all_closed(patched_async_sandbox)


@pytest.mark.asyncio
async def test_execute_closes_sandbox_when_runner_fails(monkeypatch, patched_async_sandbox, patched_agent_runner):
    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_abc123")
    monkeypatch.setenv("E2B_ENABLED", "true")
    patched_async_sandbox.fresh = True
    _, runner_cls = patched_agent_runner

    async def _boom(self, **kwargs):
        raise RuntimeError("llm exploded")

    monkeypatch.setattr(runner_cls, "run", _boom)
    with pytest.raises(RuntimeExecutionError):
        await E2BAdapter().execute(_spec("task-close-fail"))
    _assert_all_closed(patched_async_sandbox)


@pytest.mark.asyncio
async def test_execute_closes_sandbox_when_cancelled(monkeypatch, patched_async_sandbox, patched_agent_runner):
    """The coordinator's execution timeout cancels execute(); cleanup must still run."""
    import asyncio

    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_abc123")
    monkeypatch.setenv("E2B_ENABLED", "true")
    patched_async_sandbox.fresh = True
    _, runner_cls = patched_agent_runner
    started = asyncio.Event()

    async def _hang(self, **kwargs):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(runner_cls, "run", _hang)
    task = asyncio.create_task(E2BAdapter().execute(_spec("task-close-cancel")))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    _assert_all_closed(patched_async_sandbox)


@pytest.mark.asyncio
async def test_execute_closes_sandbox_when_cancelled_during_clone(
    monkeypatch, patched_async_sandbox, patched_agent_runner,
):
    """Cancellation can land before the run starts, e.g. while cloning the repo."""
    import asyncio

    from services.e2b_sandbox import E2BSandboxSession

    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_abc123")
    monkeypatch.setenv("E2B_ENABLED", "true")
    patched_async_sandbox.fresh = True
    started = asyncio.Event()

    async def _hang(self, name, arguments):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(E2BSandboxSession, "call_tool", _hang)
    spec = TaskSpec(task_id="task-clone-cancel", instruction="x", task_type="code_generation",
                    context={"repo_url": "https://github.com/example/repo"})
    task = asyncio.create_task(E2BAdapter().execute(spec))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(patched_async_sandbox.created) == 1
    assert patched_async_sandbox.created[0].killed is True
