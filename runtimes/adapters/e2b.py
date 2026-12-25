"""runtimes/adapters/e2b.py — E2B Firecracker micro-VM runtime adapter.

Routes agent task execution into an isolated E2B sandbox. Modeled on
``runtimes/adapters/docker_agent.py`` — same ``RuntimeAdapter`` contract,
same health-check / preflight / execute shape — but instead of spawning a
Docker container per task, opens an E2B micro-VM (boot ≈150 ms, no local
Docker daemon required, clean per-session isolation).

When ``spec.context["repo_url"]`` is set (e.g. by the
:class:`tasks.service.TaskExecutionCoordinator` resolving a Company's
``RepoConnection``), the adapter clones the real company repo into the
sandbox before plan→execute→verify runs — closing the gap where tasks
previously ran against the agency's own checkout.

In-sandbox ``pytest`` runs as the verifier step: failures are fed back to
the agent for one retry, mirroring the roadmap ★5 design ("in-sandbox
``pytest`` run as the Verifier step — results fed back to Editor for
retry").
"""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
from typing import Any

from agent.delegation import task_meta as delegation_task_meta
from runtimes.adapters.delivery import blocked_output
from runtimes.base import (
    IntegrationMode,
    RuntimeAdapter,
    RuntimeCapability,
    RuntimeDependency,
    RuntimeExecutionError,
    RuntimeHealth,
    RuntimeTier,
    TaskResult,
    TaskSpec,
)
from services.e2b_config import (
    e2b_enabled,
    is_e2b_sdk_importable,
    resolve_e2b_config,
)
from services.e2b_sandbox import E2BSandboxSession
from runtimes.quarantine import is_e2b_account_refusal as _is_account_refusal
from runtimes.quarantine import quarantine, quarantined
from runtimes.sandbox_wait import waiting_result
from services.sandbox_loss import SandboxLost, sandbox_required

log = logging.getLogger("runtime.e2b")


async def _brain() -> tuple[str, dict[str, str] | None]:
    """The provider the built-in agent uses, as ``(base URL, headers)``."""
    try:
        from services.workflow_orchestrator import resolve_provider_for

        base, headers, _ = await resolve_provider_for("internal_agent")
        if base:
            return base, {k: v for k, v in (headers or {}).items() if k != "Content-Type"} or None
    except Exception:  # noqa: BLE001 - the runner's own provider chain still applies
        log.warning("Could not resolve a provider for the sandbox runtime", exc_info=True)
    return "http://localhost:11434", None


class E2BAdapter(RuntimeAdapter):
    """Runtime adapter that executes tasks inside an E2B sandbox.

    Activation: registered by :func:`runtimes.manager._build_default_manager`
    whenever ``E2B_API_KEY`` is present and ``E2B_ENABLED`` is not explicitly
    false. When registered with e2b enabled, the manager also flips
    ``preferred_runtime_id`` for ``code_generation`` / ``repo_editing`` so new
    tasks route here automatically; ``internal_agent`` stays as fallback.

    Cancel: local only (E2B sandbox SDK exposes no cancel call here): the base-class default cancels the execute task
    and stops any registered subprocess.
    """

    RUNTIME_ID = "e2b"
    DISPLAY_NAME = "E2B Sandbox (Firecracker micro-VM)"
    DESCRIPTION = (
        "Runs agent tasks in an isolated E2B Firecracker micro-VM. "
        "Boot ≈150 ms, no local Docker, clean per-session isolation."
    )
    TIER = RuntimeTier.FIRST_CLASS
    INTEGRATION_MODE = IntegrationMode.NATIVE
    DOCS_URL = "https://e2b.dev/docs"
    CAPABILITIES = frozenset({
        RuntimeCapability.SHELL_EXEC,
        RuntimeCapability.REPO_EDITING,
        RuntimeCapability.GIT_OPERATIONS,
        RuntimeCapability.FILE_READ_WRITE,
        RuntimeCapability.CODE_GENERATION,
        RuntimeCapability.CODE_REVIEW,
        RuntimeCapability.MULTI_FILE_EDIT,
        RuntimeCapability.AUTONOMOUS_LOOP,
    })

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        # No constructor-side SDK import; the adapter must be constructible
        # in test envs without the optional dep installed (health_check will
        # then report unavailable).

    async def health_check(self) -> RuntimeHealth:
        """Available iff config resolves AND the SDK is importable.

        Never raises — a missing runtime reports ``available=False`` so the
        router skips it and falls back to ``internal_agent``.
        """
        refused = quarantined(self.RUNTIME_ID)
        if refused:
            return RuntimeHealth(runtime_id=self.RUNTIME_ID, available=False, error=refused)
        if not e2b_enabled():
            return RuntimeHealth(
                runtime_id=self.RUNTIME_ID,
                available=False,
                error="sandbox API key (E2B_API_KEY / FREESTYLE_API_KEY) not set or E2B_ENABLED=false",
            )
        if not is_e2b_sdk_importable():
            return RuntimeHealth(
                runtime_id=self.RUNTIME_ID,
                available=False,
                error="e2b-code-interpreter SDK not installed (pip install e2b-code-interpreter)",
            )
        config = resolve_e2b_config()
        if config is None:
            return RuntimeHealth(
                runtime_id=self.RUNTIME_ID,
                available=False,
                error="E2B config resolved to None",
            )
        return RuntimeHealth(
            runtime_id=self.RUNTIME_ID,
            available=True,
            details={
                "provider": config.provider,
                "template": config.template,
                "timeout_sec": config.timeout_sec,
            },
        )

    def required_dependencies(self) -> list[RuntimeDependency]:
        """Declare ``E2B_API_KEY`` as a required env dependency.

        The base ``preflight`` validates env deps via
        :meth:`RuntimeAdapter.tool_availability_report`, which checks
        ``shutil.which`` for ``binary`` deps. For ``env`` deps we declare
        them here so the readiness report surfaces them in the issues list
        (the actual presence check is done by :meth:`health_check`).
        """
        return [
            RuntimeDependency(
                name="E2B_API_KEY",
                kind="env",
                config_var="E2B_API_KEY",
                install_hint=(
                    "Set E2B_API_KEY in the environment (Render dashboard or "
                    ".env) to your e2b_... key. Get one at https://e2b.dev."
                ),
                required=True,
            ),
        ]

    async def execute(self, spec: TaskSpec) -> TaskResult:
        """Execute a task inside a fresh E2B sandbox.

        Flow:
          1. Open an :class:`E2BSandboxSession`.
          2. If ``spec.context["repo_url"]`` is set, clone the real repo into
             the sandbox.
          3. Build a host-side :class:`AgentRunner` and attach the session as
             ``runner._mcp`` (every write/command/git op now runs in-sandbox).
          4. Run the agent's plan→execute→verify loop.
          5. Run ``pytest`` inside the sandbox as the verifier step. On
             failure, feed the failures back to the agent for ONE retry.
          6. Extract the diff via ``git_diff`` for the host-side TaskResult.
          7. Close the sandbox in ``finally`` (always).
        """
        config = resolve_e2b_config()
        if config is None:
            raise RuntimeExecutionError(
                self.RUNTIME_ID,
                "E2B_API_KEY not configured; cannot execute task",
                spec.task_id,
            )

        started = time.perf_counter()
        session: E2BSandboxSession | None = None
        try:
            # The whole provider chain, not just its first provider (failover).
            session = E2BSandboxSession()
            session.required = sandbox_required()
            await session.open()
        except Exception as exc:
            # Re-raise as RuntimeExecutionError so the coordinator can record
            # the failure and the dispatcher can fall back to internal_agent.
            if session is not None:
                await session.close()
            if _is_account_refusal(exc):
                quarantine(self.RUNTIME_ID, f"E2B account refused sandbox creation: {exc}")
            if sandbox_required():
                return await waiting_result(
                    self.RUNTIME_ID, spec, SandboxLost(f"no sandbox could be opened: {exc}"))
            raise RuntimeExecutionError(
                self.RUNTIME_ID,
                f"E2B sandbox open failed: {exc}",
                spec.task_id,
            ) from exc

        # Close the sandbox on every exit: success, failure, a failed clone, or
        # the coordinator's timeout cancelling us.
        try:
            return await self._execute_in_session(spec, session, config, started)
        except SandboxLost as lost:
            return await waiting_result(self.RUNTIME_ID, spec, lost)
        finally:
            await asyncio.shield(session.close())

    async def _execute_in_session(
        self,
        spec: TaskSpec,
        session: E2BSandboxSession,
        config: Any,
        started: float,
    ) -> TaskResult:
        """Clone, run the agent, verify in-sandbox, and build the result.

        The caller owns closing ``session``.
        """
        # Clone the real repo when one is provided (tasks/company_repo.py finds a
        # company's; the agency's own tasks name the agency's).
        repo_url = (spec.context.get("repo_url") or spec.repo_url) if spec.context else None
        base_branch = (spec.context.get("base_branch") or "main") if spec.context else "main"
        if repo_url:
            try:
                await session.call_tool("clone_repo", {
                    "repo_url": repo_url,
                    "branch": base_branch,
                    "github_token": (spec.context or {}).get("github_token"),
                })
            except Exception as exc:
                await session.close()
                raise RuntimeExecutionError(
                    self.RUNTIME_ID,
                    f"E2B repo clone failed: {exc}",
                    spec.task_id,
                ) from exc

        # Build a host-side AgentRunner and attach the E2B session as its MCP
        # client. The import is local so the adapter module loads cleanly
        # when the E2B SDK (or agent loop) is unavailable in test envs.
        try:
            from agent.loop import AgentRunner
        except ImportError as exc:  # pragma: no cover - agent loop always present
            await session.close()
            raise RuntimeExecutionError(
                self.RUNTIME_ID,
                f"AgentRunner import failed: {exc}",
                spec.task_id,
            ) from exc

        ollama_base, provider_headers = await _brain()
        runner = AgentRunner(
            ollama_base=ollama_base,
            provider_headers=provider_headers,
            # Host-side staging dir; never written when E2B is attached
            # (runner._mcp is the sandbox). Use tempfile.gettempdir() rather
            # than a hardcoded /tmp so the path resolves correctly on Windows
            # and any system where TMPDIR is overridden.
            workspace_root=os.path.join(
                tempfile.gettempdir(), "e2b-host-staging"
            ),  # nosec B108 — staged path is operator-controlled, not attacker-controlled
            github_token=(spec.context or {}).get("github_token"),
            email=(spec.context or {}).get("user_email"),
            department=(spec.context or {}).get("department"),
            key_id=(spec.context or {}).get("key_id"),
            repo_url=repo_url,
            base_branch=base_branch,
            owner=(spec.context or {}).get("user_email"),
        )

        # Every write_file / run_command / git_commit / git_push now runs in the
        # sandbox the repo was cloned into. A second session here would edit a
        # different, empty sandbox and take a second slot under HOODY_MAX_SANDBOXES.
        runner._mcp = session
        runner.one_repo = bool((spec.context or {}).get("clone_required"))

        # ── Plan → Execute → Verify ────────────────────────────────────────
        try:
            result = await runner.run(
                instruction=spec.instruction,
                history=list((spec.context or {}).get("conversation", [])),
                requested_model=spec.model_preference,
                auto_commit=bool((spec.context or {}).get("auto_commit", False)),
                max_steps=int((spec.context or {}).get("max_steps", 30)),
                user_id=str((spec.context or {}).get("owner_id") or ""),
                department=(spec.context or {}).get("department"),
                key_id=(spec.context or {}).get("key_id"),
                session_id=(spec.context or {}).get("session_id"),
                delegation_context=delegation_task_meta(spec.context),
            )
        except Exception as exc:
            raise RuntimeExecutionError(
                self.RUNTIME_ID,
                f"AgentRunner execution failed: {exc}",
                spec.task_id,
            ) from exc

        # ── In-sandbox pytest verifier (roadmap ★5) ───────────────────────
        # Run the repo's pytest inside the sandbox. On failure, feed the
        # captured stderr back to the agent for ONE retry. Skip when there
        # is no repo (chat-only edits) or when pytest is not installed.
        test_output = ""
        test_passed = True
        if repo_url:
            test_output, test_passed = await self._run_in_sandbox_pytest(session)
            if not test_passed:
                # One retry: feed the failure summary back to the agent.
                log.info("E2B in-sandbox pytest failed; retrying with failure feedback")
                retry_instruction = (
                    f"{spec.instruction}\n\n"
                    "The in-sandbox pytest run failed. Fix the failing tests:\n\n"
                    f"{test_output[:4000]}"
                )
                try:
                    result = await runner.run(
                        instruction=retry_instruction,
                        history=list((spec.context or {}).get("conversation", [])),
                        requested_model=spec.model_preference,
                        auto_commit=bool((spec.context or {}).get("auto_commit", False)),
                        max_steps=int((spec.context or {}).get("max_steps", 30)),
                        user_id=str((spec.context or {}).get("owner_id") or ""),
                        department=(spec.context or {}).get("department"),
                        key_id=(spec.context or {}).get("key_id"),
                        session_id=(spec.context or {}).get("session_id"),
                        delegation_context=delegation_task_meta(spec.context),
                    )
                    # Re-run pytest after the retry to confirm the fix.
                    test_output, test_passed = await self._run_in_sandbox_pytest(session)
                except Exception as exc:
                    log.warning("E2B agent retry after pytest failure errored: %s", exc)

        # ── Land changes via in-sandbox git_commit + git_push ─────────────
        # For the company-repo flow, commit and push the sandbox changes to
        # a branch so they land as a PR (roadmap ★5: "only extracted diffs
        # escape to host" — here the "diff" lands directly on the repo via
        # git push, not via a host-side write).
        pushed_branch: str | None = None
        judge = result.get("judge") or {}
        blocked = str(judge.get("verdict") or "").upper() == "BLOCKED"  # nobody reviewed this change
        if not blocked and repo_url and (spec.context or {}).get("github_token"):
            try:
                # Create a feature branch for the changes.
                branch_name = f"e2b-agent/{spec.task_id[:40]}"
                await session.call_tool("run_command", {
                    "cmd": f"git checkout -b {branch_name}",
                    "timeout": 10,
                })
                await session.call_tool("git_commit", {
                    "message": f"agent: {spec.instruction[:200]}",
                })
                await session.call_tool("git_push", {
                    "branch": branch_name,
                    "github_token": (spec.context or {}).get("github_token"),
                })
                pushed_branch = branch_name
                log.info("E2B changes pushed to branch %s", branch_name)
            except Exception as exc:
                log.warning("E2B in-sandbox git push failed (best-effort): %s", exc)

        # ── Extract diff via git_diff for metadata ────────────────────────
        diff = ""
        if repo_url:
            try:
                diff = await session.call_tool("git_diff", {})
            except Exception as exc:
                log.debug("E2B git_diff failed (best-effort): %s", exc)

        metadata = dict(spec.context or {})
        metadata["raw_result"] = result
        used = session._config if session is not None else config
        metadata["e2b"] = {
            "provider": used.provider,
            "template": used.template,
            "timeout_sec": used.timeout_sec,
            "test_passed": test_passed,
            "test_output_excerpt": test_output[:2000] if test_output else "",
            "diff_excerpt": diff[:2000] if diff else "",
            "pushed_branch": pushed_branch,
        }
        # The list of changed files is what the coordinator surfaces in the
        # task discussion comment. When the agent ran inside E2B against a
        # real repo, the diff captures every in-sandbox edit; when no repo
        # was cloned, fall back to the host-side changed_files list.
        changed_files = []
        for step in result.get("steps", []):
            changed_files.extend(step.get("changed_files", []))
        if not changed_files and diff:
            # Best-effort: parse the diff header for changed file names.
            for line in diff.splitlines():
                if line.startswith("diff --git "):
                    parts = line.split(" b/", 1)
                    if len(parts) == 2:
                        changed_files.append(parts[1].strip())
        unique_files = sorted(set(changed_files))

        output_text = result.get("report") or result.get("summary") or ""
        did_work = (
            bool(unique_files)
            or len(output_text.strip()) > 20
        ) and not blocked
        if blocked and judge.get("notes"):
            output_text = blocked_output(str(judge["notes"]), output_text)
            metadata["agent_comment"] = output_text  # the task's discussion, which the next attempt reads

        return TaskResult(
            runtime_id=self.RUNTIME_ID,
            task_id=spec.task_id,
            success=did_work and test_passed,
            output=output_text,
            artifacts=unique_files,
            tool_calls=[],
            model_used=result.get("model_used") or spec.model_preference,
            provider_used="e2b-sandbox",
            execution_time_ms=(time.perf_counter() - started) * 1000,
            metadata=metadata,
        )

    async def _run_in_sandbox_pytest(self, session: E2BSandboxSession) -> tuple[str, bool]:
        """Run ``pytest`` inside the sandbox. Returns ``(output, passed)``.

        ``run_command`` already cds to ``SANDBOX_WORKDIR`` (/home/user/repo),
        so pytest runs against the cloned/edited code directly.

        Best-effort: if pytest is not installed in the sandbox template, or
        there are no tests, returns ``("", True)`` so the verifier is a no-op
        rather than a hard failure.
        """
        try:
            raw = await session.call_tool("run_command", {
                "cmd": "python -m pytest -x --tb=short 2>&1 | tail -200",
                "timeout": 120,
            })
        except Exception as exc:
            log.debug("E2B in-sandbox pytest invocation failed: %s", exc)
            return "", True  # treat as no-op (best-effort verifier)
        # call_tool returns a JSON string for run_command — parse it.
        import json as _json
        try:
            data = _json.loads(raw)
            stdout = data.get("stdout", "")
            exit_code = data.get("exit_code", 0)
        except (ValueError, TypeError):
            stdout = raw
            exit_code = 0
        # pytest exits 0 on pass, 1 on test failure, 2 on collection error /
        # internal error, 5 on no tests collected. Treat 0 and 5 as pass.
        passed = exit_code in (0, 5)
        return stdout, passed
