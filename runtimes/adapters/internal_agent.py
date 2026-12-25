"""Internal runtime adapter that executes tasks via the built-in AgentRunner.

Routes through free cloud LLMs in priority order:
  1. Nvidia NIM        (NVIDIA_API_KEY)
  2. DeepSeek API      (DEEPSEEK_API_KEY)
  3. Groq              (GROQ_API_KEY)
  4. Qwen/DashScope    (DASHSCOPE_API_KEY / QWEN_API_KEY)
  5. OpenRouter        (OPENROUTER_API_KEY)
  6. Together AI free  (TOGETHER_API_KEY)
  7. Local Ollama      (last resort — no key required)
"""

from __future__ import annotations

import asyncio
import functools
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from agent import earlier_attempts
from agent.delegation import task_meta as delegation_task_meta
from agent.loop import AgentRunner
from agent.run_resume import RunResume
from packages.ai.router import ProviderConfig, _normalize_nvidia_base_url
from packages.task_dirs import TaskDir, claim, release
from runtimes.adapters.delivery import assess_delivery, clone_repo_workspace
from runtimes.adapters.workspace_baseline import copy_ignore, git_baseline, only_vanished_files, remove_tree
from runtimes.adapters.harness_sync import persist_spec, seed_spec
from runtimes.adapters.kept_edits import edit_comments, really_deleted, start_point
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
from runtimes.sandbox_wait import waiting_result
from services.sandbox_extract import left_out, project_name, too_large
from services.sandbox_loss import SandboxLost, sandbox_required

# Nvidia NIM endpoint — OpenAI-compatible, free tier.
# NOTE: do NOT include /v1 in the base URL; the downstream OpenAI-compatible
# URL builders (_openai_url, AgentRunner._chat_text) append it themselves.
_NVIDIA_BASE_URL = "https://integrate.api.nvidia.com"


def _resolve_nvidia_default_model() -> str:
    """Resolve the NVIDIA default model via the catalog (UNIT 7).

    Was hardcoded to ``meta/llama-3.3-70b-instruct`` — now consults the
    catalog so a UI Apply or a ``config/models.yaml`` edit is reflected
    without a redeploy. Falls back to the legacy hardcoded value on
    import error so this module never breaks the agent runtime.
    """
    try:
        from packages.ai.brain_config import (
            PROVIDER_CANDIDATES,
            SAFE_DEFAULT_MODEL,
        )
        cands = PROVIDER_CANDIDATES.get("nvidia") or []
        # First candidate is the catalog preset for nvidia's executor role.
        if cands:
            return cands[0]
        return SAFE_DEFAULT_MODEL
    except Exception:
        # nemotron-3-super-120b-a12b retired 2026-10-30 (HTTP 404, issue #1813).
        return "nvidia/nemotron-3.5-super-vl-120b-a12b"


_NVIDIA_DEFAULT_MODEL = _resolve_nvidia_default_model()


def _nvidia_provider_chain() -> list[ProviderConfig]:
    """Build Nvidia NIM provider config from env.  Empty list when key is absent."""
    key = (
        os.environ.get("NVIDIA_API_KEY")
        or os.environ.get("NVidiaApiKey")
        or ""
    ).strip()
    if not key:
        return []
    base = _normalize_nvidia_base_url(os.environ.get("NVIDIA_BASE_URL") or _NVIDIA_BASE_URL)
    return [
        ProviderConfig(
            provider_id="nvidia-nim",
            type="openai-compatible",
            base_url=base,
            api_key=key,
            default_model=os.environ.get("NVIDIA_DEFAULT_MODEL") or _NVIDIA_DEFAULT_MODEL,
            priority=0,
        )
    ]


def _best_cloud_primary_base(local_ollama_base: str) -> str:
    """Return the highest-priority available cloud LLM base URL.

    Tries free cloud providers in priority order. Falls back to local Ollama
    only when no cloud key is configured, keeping local out of the fallback
    chain when a cloud alternative exists.
    """
    nvidia_key = (os.environ.get("NVIDIA_API_KEY") or os.environ.get("NVidiaApiKey") or "").strip()
    if nvidia_key:
        return _normalize_nvidia_base_url(os.environ.get("NVIDIA_BASE_URL") or _NVIDIA_BASE_URL)

    zen_key = os.environ.get("OPENCODE_ZEN_API_KEY")
    if zen_key:
        return (os.environ.get("OPENCODE_ZEN_BASE_URL") or "https://gateway.opencode.ai/v1").rstrip("/")

    if os.environ.get("DEEPSEEK_API_KEY"):
        return (os.environ.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").rstrip("/")

    if os.environ.get("GROQ_API_KEY"):
        return "https://api.groq.com/openai/v1"

    if os.environ.get("DASHSCOPE_API_KEY") or os.environ.get("QWEN_API_KEY"):
        return (
            os.environ.get("DASHSCOPE_BASE_URL")
            or "https://dashscope.aliyuncs.com/compatible-mode/v1"
        ).rstrip("/")

    if os.environ.get("OPENROUTER_API_KEY"):
        return (os.environ.get("OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1").rstrip("/")

    if os.environ.get("TOGETHER_API_KEY"):
        return (os.environ.get("TOGETHER_BASE_URL") or "https://api.together.xyz/v1").rstrip("/")

    if os.environ.get("MISTRAL_API_KEY"):
        return "https://api.mistral.ai/v1"

    if os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"):
        return "https://generativelanguage.googleapis.com/v1beta/openai"

    _cf_token = os.environ.get("CLOUDFLARE_API_TOKEN")
    _cf_account = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    if _cf_token and _cf_account:
        return f"https://api.cloudflare.com/client/v4/accounts/{_cf_account}/ai/v1"

    if os.environ.get("HF_TOKEN") or os.environ.get("HUGGINGFACE_API_TOKEN"):
        return (os.environ.get("HF_BASE_URL") or "https://api-inference.huggingface.co/v1").rstrip("/")

    if os.environ.get("ZHIPU_API_KEY"):
        return "https://open.bigmodel.cn/api/paas/v4"

    if os.environ.get("MINIMAX_API_KEY"):
        return "https://api.minimax.chat/v1"

    return local_ollama_base


def _remaining_budget_s(context: dict[str, Any]) -> float | None:
    """Seconds left before the caller's ``time_budget_deadline`` (epoch), or None.

    Floors at 1s so a run that starts after the deadline stops at its first
    step boundary instead of falling back to "no budget". A bare
    ``time_budget_s`` is still honoured for callers that pass a duration.
    """
    deadline = context.get("time_budget_deadline")
    if deadline is not None:
        try:
            return max(1.0, float(deadline) - time.time())
        except (TypeError, ValueError):
            return None
    budget = context.get("time_budget_s")
    return float(budget) if budget else None


async def _finish_through_cancels(coro: Any) -> None:
    """Await *coro* to completion even if this task is cancelled again meanwhile.

    A bare ``asyncio.shield`` returns at the second cancel, so ``execute`` would
    report the run cancelled while sandbox close and worktree removal still ran.
    The caller re-raises its own ``CancelledError`` afterwards.
    """
    task = asyncio.ensure_future(coro)
    while not task.done():
        try:
            await asyncio.shield(task)
        except (Exception, asyncio.CancelledError):  # noqa: BLE001 - result read below
            pass
    task.result()


class InternalAgentAdapter(RuntimeAdapter):
    """Built-in agent loop — Nvidia NIM primary, Ollama fallback.

    Cancel: local only (in-process agent loop exposes no cancel call here): the base-class
    default cancels the execute task and stops any registered subprocess.
    """

    RUNTIME_ID = "internal_agent"
    DISPLAY_NAME = "Internal Agent (Nvidia NIM)"
    DESCRIPTION = "Built-in agent loop — routes through Nvidia NIM free models with Ollama as fallback."
    TIER = RuntimeTier.FIRST_CLASS
    INTEGRATION_MODE = IntegrationMode.NATIVE
    DOCS_URL = ""
    CAPABILITIES = frozenset(
        {
            RuntimeCapability.CODE_GENERATION,
            RuntimeCapability.CODE_REVIEW,
            RuntimeCapability.REPO_EDITING,
            RuntimeCapability.FILE_READ_WRITE,
            RuntimeCapability.TOOL_USE,
            RuntimeCapability.SHELL_EXEC,
            RuntimeCapability.AUTONOMOUS_LOOP,
        }
    )

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        # Ollama base URL is UI-configurable (DB-persisted via the Brain card)
        # so a local/tunnelled Ollama can be the brain with no env edit. An
        # explicit config value still wins; otherwise the DB/env/default resolver.
        _resolved_ollama_base: str | None = None
        try:
            from packages.ai.brain_config import resolve_ollama_base_url
            _resolved_ollama_base = resolve_ollama_base_url()
        except Exception:  # pragma: no cover - defensive
            _resolved_ollama_base = None
        self._ollama_base = (
            (config or {}).get("ollama_base")
            or _resolved_ollama_base
            or os.environ.get("OLLAMA_BASE")
            or os.environ.get("OLLAMA_BASE_URL")
            or "http://localhost:11434"
        )
        self._workspace_root = (
            (config or {}).get("workspace_root")
            or str(Path(__file__).resolve().parents[2])
        )
        self._task_harness_required = str(
            (config or {}).get("task_harness_required", os.environ.get("TASK_HARNESS_REQUIRED", "false"))
        ).lower() == "true"

    def required_dependencies(self) -> list[RuntimeDependency]:
        """
        Return runtime dependencies required by this adapter.
        
        Returns:
            list[RuntimeDependency]: An empty list when a task harness is not required; otherwise a list containing a single `RuntimeDependency` for the `task-harness` with `config_var="TASK_HARNESS_BIN"` and an install hint.
        """
        if not self._task_harness_required:
            return []
        return [
            RuntimeDependency(
                name="task-harness",
                config_var="TASK_HARNESS_BIN",
                install_hint="Install a compatible harness and point TASK_HARNESS_BIN at it.",
            )
        ]

    async def health_check(self) -> RuntimeHealth:
        """
        Determine availability of the internal agent runtime.

        Checks cloud providers in the same priority order as ``_best_cloud_primary_base()``:
        Nvidia NIM → OpenCode Zen → DeepSeek → Groq → DashScope → OpenRouter →
        Together → Mistral → Google Gemini → Cloudflare → HuggingFace → ZhiPu →
        MiniMax.  If ANY cloud provider key is configured, the runtime is reported
        available without a network probe (assumes the provider is reachable).

        Falls back to a local Ollama HTTP probe only when no cloud key is present.
        The Ollama probe is lightweight (GET on the configured base URL, 2 s timeout)
        and only marks the runtime unavailable when it definitively fails.

        Returns:
            RuntimeHealth: ``available=True`` when any cloud key or a reachable
            Ollama endpoint is found; ``available=False`` with a diagnostic error
            otherwise.
        """
        # Check ALL cloud providers that _best_cloud_primary_base() knows about.
        # If any key is set, assume the provider is reachable (same best-effort
        # assumption already made for Nvidia).  This matches the actual execution
        # path where AgentRunner routes through whichever cloud provider is
        # configured — so the health check must not report "unavailable" when a
        # working cloud provider (e.g. DeepSeek) exists but isn't Nvidia.
        cloud_keys: list[tuple[str, str]] = [
            ("nvidia-nim", "NVIDIA_API_KEY"),
            ("nvidia-nim", "NVidiaApiKey"),
            ("opencode-zen", "OPENCODE_ZEN_API_KEY"),
            ("deepseek", "DEEPSEEK_API_KEY"),
            ("groq", "GROQ_API_KEY"),
            ("dashscope", "DASHSCOPE_API_KEY"),
            ("dashscope", "QWEN_API_KEY"),
            ("openrouter", "OPENROUTER_API_KEY"),
            ("together", "TOGETHER_API_KEY"),
            ("mistral", "MISTRAL_API_KEY"),
            ("google-gemini", "GOOGLE_API_KEY"),
            ("google-gemini", "GEMINI_API_KEY"),
            # Cloudflare requires BOTH token AND account ID — single-key check
            # would falsely report healthy when only one is set.
            ("cloudflare", ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID")),
            ("huggingface", "HF_TOKEN"),
            ("huggingface", "HUGGINGFACE_API_TOKEN"),
            ("zhipu", "ZHIPU_API_KEY"),
            ("minimax", "MINIMAX_API_KEY"),
        ]
        for provider_label, env_spec in cloud_keys:
            if isinstance(env_spec, tuple):
                # Multi-key requirement (e.g. Cloudflare needs token + account)
                if all(os.environ.get(k, "").strip() for k in env_spec):
                    return RuntimeHealth(
                        runtime_id=self.RUNTIME_ID,
                        available=True,
                        details={
                            "workspace_root": self._workspace_root,
                            "provider": provider_label,
                            "source": f"env:{','.join(env_spec)}",
                        },
                    )
            elif os.environ.get(env_spec, "").strip():
                return RuntimeHealth(
                    runtime_id=self.RUNTIME_ID,
                    available=True,
                    details={
                        "workspace_root": self._workspace_root,
                        "provider": provider_label,
                        "source": f"env:{env_spec}",
                    },
                )

        # No cloud key found — probe local Ollama as the last resort.
        import httpx
        base = (os.environ.get("OLLAMA_BASE") or os.environ.get("OLLAMA_BASE_URL") or self._ollama_base).rstrip("/")
        probe_url = f"{base}/v1/health" if base.endswith(":11434") else base
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(probe_url)
            if resp.status_code >= 200 and resp.status_code < 400:
                return RuntimeHealth(
                    runtime_id=self.RUNTIME_ID,
                    available=True,
                    details={"workspace_root": self._workspace_root, "provider": "ollama", "probe_url": probe_url},
                )
            return RuntimeHealth(
                runtime_id=self.RUNTIME_ID,
                available=False,
                error=f"Ollama probe returned HTTP {resp.status_code} at {probe_url}",
                details={"workspace_root": self._workspace_root, "provider": "ollama"},
            )
        except Exception:
            pass
        return RuntimeHealth(
            runtime_id=self.RUNTIME_ID,
            available=False,
            error=(
                "No cloud provider API key configured and local Ollama not reachable. "
                "Set any of NVIDIA_API_KEY, DEEPSEEK_API_KEY, GROQ_API_KEY, "
                "TOGETHER_API_KEY, HF_TOKEN, etc. to enable the internal agent runtime."
            ),
            details={"workspace_root": self._workspace_root, "provider": "none"},
        )

    async def execute(self, spec: TaskSpec) -> TaskResult:
        """
        Execute a TaskSpec using the internal AgentRunner and convert the agent's outcome into a TaskResult.
        
        Parameters:
            spec (TaskSpec): Specification of the task to run, including instruction, model preference, workspace path, and contextual keys used to configure the runner (e.g., conversation, auto_commit, max_steps, owner_id, department, key_id, session_id).
        
        Returns:
            TaskResult: Aggregated result of the execution containing:
                - success: true when files were modified or applied steps exist, or when the agent produced a substantive textual report/summary (more than ~20 characters), unless the judge verdict is "BLOCKED".
                - output: the agent's report or summary.
                - artifacts: sorted list of unique file paths the agent changed.
                - model_used: model requested or chosen (falls back to a default).
                - provider_used: "nvidia-nim" when an NVIDIA provider chain was active, otherwise "ollama".
                - execution_time_ms and metadata (includes the raw agent result, changed_files, agent_comment, and task status/review info when applicable).
        
        Raises:
            RuntimeExecutionError: If the AgentRunner fails during execution.
        """
        base_workspace = spec.workspace_path or self._workspace_root
        worktree_path, worktree_tmp = await self._open_workspace(spec, base_workspace)
        removed: list[str] = []  # filled by whoever removes the folder: a retry may reuse its name
        try:
            return await self._execute_in(spec, base_workspace, worktree_path, worktree_tmp, removed)
        except SandboxLost as lost:
            if not removed:
                await self._remove_for_sure(base_workspace, worktree_path, worktree_tmp)
            return await waiting_result(self.RUNTIME_ID, spec, lost)
        except BaseException:
            if not removed:
                await _finish_through_cancels(asyncio.to_thread(
                    self._remove_worktree, base_workspace, worktree_path, worktree_tmp))
            raise

    async def _execute_in(
        self, spec: TaskSpec, base_workspace: str, worktree_path: str,
        _worktree_tmp: "tempfile.TemporaryDirectory | None", removed: list[str],
    ) -> TaskResult:
        """Run the task in its own folder, *worktree_path*, and remove that folder."""
        nvidia_chain = _nvidia_provider_chain()

        # Resolve LLM provider through the per-surface policy (honours allow_paid
        # gating, explicit surface assignment, and failover exclusion). Falls
        # back to the legacy _best_cloud_primary_base chain when the policy
        # module is unavailable.
        provider_headers: dict[str, str] = {}
        ia_model: str | None = None
        primary_base = _best_cloud_primary_base(self._ollama_base)
        try:
            from services.workflow_orchestrator import resolve_provider_for
            ia_base, ia_headers, ia_model = await resolve_provider_for("internal_agent")
            if ia_base:
                primary_base = ia_base
            if ia_headers:
                provider_headers = dict(ia_headers)
                provider_headers.pop("Content-Type", None)
        except Exception:
            provider_headers = {}

        # --- Worktree isolation -------------------------------------------
        # Each task executes in its own git worktree (or a temp dir copy if
        # the workspace is not a git repo).  This prevents concurrent tasks
        # from clobbering each other's in-flight edits.
        _start = await asyncio.to_thread(start_point, worktree_path)
        # A task shipped to an external repo must not exchange harness state with
        # the agency's own workspace.
        _sync_harness = not spec.context.get("repo_url")
        _harness_seeded: frozenset[str] = frozenset()
        if _sync_harness:
            _harness_seeded = seed_spec(base_workspace, worktree_path)
        # ------------------------------------------------------------------

        if not provider_headers:
            nvidia_key = (os.environ.get("NVIDIA_API_KEY") or os.environ.get("NVidiaApiKey") or "").strip()
            normalized_primary = primary_base.rstrip("/")
            nvidia_normalized = _normalize_nvidia_base_url(os.environ.get("NVIDIA_BASE_URL") or _NVIDIA_BASE_URL).rstrip("/")
            if nvidia_key and normalized_primary == nvidia_normalized:
                provider_headers = {"Authorization": f"Bearer {nvidia_key}"}
            elif os.environ.get("DEEPSEEK_API_KEY") and "deepseek" in normalized_primary:
                provider_headers = {"Authorization": f"Bearer {os.environ['DEEPSEEK_API_KEY']}"}
            elif os.environ.get("GROQ_API_KEY") and "groq" in normalized_primary:
                provider_headers = {"Authorization": f"Bearer {os.environ['GROQ_API_KEY']}"}
            elif os.environ.get("OPENROUTER_API_KEY") and "openrouter" in normalized_primary:
                provider_headers = {"Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}"}
            elif os.environ.get("TOGETHER_API_KEY") and "together" in normalized_primary:
                provider_headers = {"Authorization": f"Bearer {os.environ['TOGETHER_API_KEY']}"}
            elif os.environ.get("DASHSCOPE_API_KEY") or os.environ.get("QWEN_API_KEY"):
                dash_key = os.environ.get("DASHSCOPE_API_KEY") or os.environ.get("QWEN_API_KEY") or ""
                if dash_key and "dashscope" in normalized_primary:
                    provider_headers = {"Authorization": f"Bearer {dash_key}"}

        runner = AgentRunner(
            ollama_base=primary_base,
            workspace_root=worktree_path,
            provider_headers=provider_headers or None,
            github_token=spec.context.get("github_token"),
            email=spec.context.get("user_email"),
            department=spec.context.get("department"),
            key_id=spec.context.get("key_id"),
            repo_url=spec.context.get("repo_url"),
            base_branch=spec.context.get("base_branch", "main"),
            owner=spec.context.get("user_email"),
        )

        runner.one_repo = bool(spec.context.get("clone_required"))
        runner.resume = RunResume.from_context(spec.context, worktree_path)

        started = time.perf_counter()

        # ── E2B sandbox attach (roadmap ★5) ────────────────────────────────
        # When E2B is enabled (E2B_ENABLED=true, E2B_API_KEY set, SDK
        # importable), open a Firecracker micro-VM and attach it as
        # runner._mcp so every write_file / read_file / run_command /
        # apply_diff / git_commit / git_push / clone_repo executes inside
        # the sandbox instead of against the host worktree.
        #
        # Data-flow (post-fix):
        #   1. Seed the sandbox from the host worktree (tar tracked files
        #      into the sandbox's /home/user/repo).
        #   2. Run the agent — all reads/writes/commands hit the sandbox.
        #   3. Extract changed files back to the host worktree so the
        #      existing changed_files collection + auto-commit work.
        #
        # Falls back gracefully to today's local path when E2B is
        # unavailable — maybe_attach_e2b returns None and the runner
        # keeps its original (None) _mcp, routing through local WorkspaceTools.
        _e2b_session = None
        try:
            from services.e2b_sandbox import maybe_attach_e2b
            _e2b_session = await maybe_attach_e2b(runner, spec, required=sandbox_required())
        except Exception as _e2b_exc:  # pragma: no cover - defensive
            if sandbox_required():
                raise SandboxLost(f"no sandbox could be attached: {_e2b_exc}") from _e2b_exc
            self._log.debug("E2B attach failed; using local tools: %s", _e2b_exc)
            _e2b_session = None

        # Seed the sandbox so the agent can read the files it's meant to edit.
        # Two paths:
        # 1. repo_url present (company-repo or self-repo flow) → clone the real
        #    repo into the sandbox via the clone_repo MCP tool.
        # 2. No repo_url → seed from the host worktree (tar git-tracked files).
        # Cancellation (the coordinator's timeout) can land here too, before the
        # run starts; the sandbox and worktree are released either way.
        try:
            await self._seed_sandbox(_e2b_session, spec, worktree_path)
        except (asyncio.CancelledError, SandboxLost):
            await _finish_through_cancels(self._cleanup_failed_run(
                _sync_harness, worktree_path, base_workspace, _harness_seeded,
                _worktree_tmp, _e2b_session, removed,
            ))
            raise

        try:
            # Resolve model: prefer spec → North Mini Code default (when the
            # active provider can serve it) → Nvidia default → leave None (auto).
            #
            # resolve_coding_model_preference() returns North's id only when the
            # NORTH_MINI_CODE_DEFAULT flag is on AND the active provider is one
            # that hosts it (local Ollama / OpenRouter free); it returns None on
            # NVIDIA-only production, so this can never force an unreachable
            # model. A non-None value makes the whole plan→execute→verify loop
            # run on North — its intended single-model agentic-harness usage.
            model = spec.model_preference
            if not model:
                try:
                    from packages.ai.brain_config import resolve_coding_model_preference
                    model = resolve_coding_model_preference()
                except Exception as exc:  # noqa: BLE001 — never block execution on the resolver
                    self._log.debug("resolve_coding_model_preference failed (%s)", exc, exc_info=True)
                    model = None
            if not model and ia_model:
                model = ia_model  # the resolved endpoint's own model, not NVIDIA's
            if not model and nvidia_chain:
                model = nvidia_chain[0].default_model

            # auto_commit can be requested via task context; defaults off so the
            # agent writes files but lets the user review before committing.
            auto_commit = bool(spec.context.get("auto_commit", False))

            # NOTE: the orchestrator bypass is intentionally NOT set here. This
            # adapter is also reachable via the direct `/runtimes/{id}/execute` API
            # (runtimes/api.py), and that path must stay gated so direct callers
            # cannot skip workflow approval. The bypass is instead set by the
            # *sanctioned* background caller (TaskExecutionCoordinator.execute) and
            # by the CEO Agency cycle, both of which are autonomous, gate-aware
            # execution paths.
            result = await runner.run(
                instruction=earlier_attempts.mark_text(spec.instruction, spec.context.get("conversation") or []),
                history=earlier_attempts.mark(spec.context.get("conversation") or []),
                requested_model=model,
                auto_commit=auto_commit,
                max_steps=int(spec.context.get("max_steps") or os.environ.get("AGENT_MAX_STEPS", "30")),
                user_id=str(spec.context.get("owner_id") or ""),
                department=spec.context.get("department"),
                key_id=spec.context.get("key_id"),
                session_id=spec.context.get("session_id"),
                time_budget_s=_remaining_budget_s(spec.context),
                delegation_context=delegation_task_meta(spec.context),
            )
        except SandboxLost as lost:
            lost.progress = runner.resume
            await _finish_through_cancels(self._cleanup_failed_run(
                _sync_harness, worktree_path, base_workspace, _harness_seeded,
                _worktree_tmp, _e2b_session, removed,
            ))
            raise
        except asyncio.CancelledError:
            # The coordinator's execution timeout cancels this coroutine. Without
            # this branch the sandbox was never closed: its SDK client (aiohttp for
            # Daytona) leaked and surfaced later as "Unclosed client session".
            # Shielded so the cleanup itself is not cut short by the cancellation.
            await _finish_through_cancels(self._cleanup_failed_run(
                _sync_harness, worktree_path, base_workspace, _harness_seeded,
                _worktree_tmp, _e2b_session, removed,
            ))
            raise
        except Exception as exc:
            await self._cleanup_failed_run(
                _sync_harness, worktree_path, base_workspace, _harness_seeded,
                _worktree_tmp, _e2b_session, removed,
            )
            raise RuntimeExecutionError(self.RUNTIME_ID, str(exc), spec.task_id) from exc

        # Close the E2B sandbox now that the agent run is complete (best-effort).
        # Before closing, extract changed files from the sandbox back to the
        # host worktree so the existing changed_files collection + auto-commit
        # see the sandbox's edits. This is the "writes go to sandbox, diffs
        # escape to host" model made real.
        if _e2b_session is not None:
            try:
                await self._extract_and_close(_e2b_session, worktree_path)
            except SandboxLost as lost:
                if (result.get("commits") or result.get("pr_url") or result.get("interrupted")
                        or getattr(runner, "copied_back", False)):
                    # The work is out, saved or copied already: only a last copy of it is missing.
                    self._log.warning("Sandbox lost after the work was finished: %s", lost)
                    await _e2b_session.close()
                else:
                    await _finish_through_cancels(self._cleanup_failed_run(
                        _sync_harness, worktree_path, base_workspace, _harness_seeded,
                        _worktree_tmp, _e2b_session, removed,
                    ))
                    raise
            except asyncio.CancelledError:
                await _finish_through_cancels(self._cleanup_failed_run(
                    _sync_harness, worktree_path, base_workspace, _harness_seeded,
                    _worktree_tmp, _e2b_session, removed,
                ))
                raise

        # Collect every file that was actually written to disk across all steps.
        changed_files: list[str] = []
        for step in result.get("steps", []):
            changed_files.extend([*step.get("changed_files", []), *(step.get("moved_files") or [])])
            gone = set(step.get("deleted_files") or [])
            changed_files = [f for f in changed_files if project_name(f) not in gone]
        left = left_out(_e2b_session, changed_files)  # moved ones too: the old place is already gone
        unique_files = sorted({f for f in changed_files if project_name(f) not in left})

        metadata = dict(spec.context)
        metadata["raw_result"] = result
        metadata["changed_files"] = unique_files
        if spec.context.get("task", {}).get("requires_approval"):
            metadata["task_status"] = "in_review"
            metadata["review_reason"] = "Awaiting human approval"

        # Prefer the rich markdown report for the task discussion comment.
        # Falls back to the one-liner summary when report is unavailable.
        agent_comment = result.get("report") or result.get("summary") or ""
        if agent_comment:
            metadata["agent_comment"] = agent_comment

        # Determine actual success: the agent must have either changed files or
        # produced a non-empty text output.  An empty plan (0 steps executed) or
        # all-failed steps with no output is treated as a failure so the task is
        # not silently moved to DONE without any real work.
        steps = result.get("steps") or []
        applied_steps = [s for s in steps if s.get("status") == "applied"]
        failed_steps = [s for s in steps if s.get("status") == "failed"]
        output_text = result.get("report") or result.get("summary") or ""
        judge_verdict = str((result.get("judge") or {}).get("verdict") or "").upper()

        # Step-success-ratio gate: a task with planned steps needs ALL steps
        # applied to count as fully done. If ANY step failed, the task is
        # marked as failed so the CEO can create a follow-up task to fix the
        # remaining issues. This prevents the "7/9 applied → DONE" bug where
        # 2 failed steps (syntax errors, incomplete content) are silently
        # dropped and the agency never follows up.
        #
        # Exception: pure analysis/report tasks (0 planned steps) pass if they
        # produced non-empty output.
        total_steps = len(steps)
        step_success_ratio = (len(applied_steps) / total_steps) if total_steps else None
        steps_ok = step_success_ratio is None or step_success_ratio >= 1.0

        did_work = (
            steps_ok
            and (bool(unique_files or applied_steps) or (not steps and len(output_text.strip()) > 20))
            and judge_verdict != "BLOCKED"
            and not result.get("interrupted")
        )
        metadata["interrupted"] = result.get("interrupted")

        # Clean up the isolated worktree once the agent is done.
        try:
            deleted = await asyncio.to_thread(really_deleted, worktree_path, _start, [
                f for step in steps for f in step.get("deleted_files") or []])
            if did_work and not (auto_commit and result.get("pr_url")):
                metadata["edit_comments"] = await asyncio.to_thread(
                    edit_comments, worktree_path, _start, unique_files)
            if _sync_harness:
                await asyncio.to_thread(persist_spec, worktree_path, base_workspace, _harness_seeded)
        finally:
            removed.append(worktree_path)
            await self._remove_for_sure(base_workspace, worktree_path, _worktree_tmp)

        delivery = assess_delivery(
            did_work=did_work,
            output=output_text,
            auto_commit=auto_commit,
            task_type=spec.task_type or "",
            changed_files=[*unique_files, *deleted],
            commits=list(result.get("commits") or []),
            pr_url=result.get("pr_url"),
            judge_verdict=judge_verdict,
            judge_notes=str((result.get("judge") or {}).get("notes") or ""),
            pr_blockers=list(result.get("pr_blockers") or []),
        )
        did_work, output_text = delivery.success, delivery.output
        if left:
            did_work, output_text = False, f"Not delivered: {too_large(left)}\n\n{output_text}"
        if output_text.startswith("Not delivered"):
            # Posted as a task comment, so the next attempt sees what to fix.
            metadata["agent_comment"] = f"{metadata.get('agent_comment', '')}\n\n{output_text}".strip()
        if delivery.task_status and "task_status" not in metadata:
            metadata["task_status"] = delivery.task_status
            metadata["review_reason"] = delivery.review_reason

        # If the task failed the step-success-ratio gate, prepend a clear
        # failure summary to the output so the task's error_message (set by
        # _apply_result when success=False) explains what went wrong.
        if not did_work and total_steps > 0 and step_success_ratio is not None and step_success_ratio < 1.0:
            failure_summary = (
                f"Task marked as FAILED: {len(applied_steps)}/{total_steps} steps "
                f"applied ({step_success_ratio:.0%} < 100% threshold). "
                f"{len(failed_steps)} step(s) failed. "
                f"Agent report: {output_text[:500]}"
            )
            output_text = failure_summary

        provider_label = "nvidia-nim" if nvidia_chain and "nvidia" in primary_base.lower() else "ollama"
        return TaskResult(
            runtime_id=self.RUNTIME_ID,
            task_id=spec.task_id,
            success=did_work,
            output=output_text,
            artifacts=unique_files,
            tool_calls=[],
            model_used=model or _NVIDIA_DEFAULT_MODEL,
            provider_used=provider_label,
            execution_time_ms=(time.perf_counter() - started) * 1000,
            metadata=metadata,
        )

    # ── Worktree helpers ──────────────────────────────────────────────────────

    async def _open_workspace(
        self, spec: TaskSpec, base_workspace: str
    ) -> "tuple[str, tempfile.TemporaryDirectory | None]":
        """A fresh clone when the task ships to a repo, else a local worktree."""
        from services.disk_guard import DiskFullError, require_room

        try:
            await asyncio.to_thread(require_room)
        except DiskFullError as exc:
            raise RuntimeExecutionError(self.RUNTIME_ID, str(exc), spec.task_id) from exc
        repo_url = spec.context.get("repo_url")
        if repo_url:
            tmp = await clone_repo_workspace(
                repo_url,
                spec.context.get("base_branch", "main"),
                spec.context.get("github_token") or "",
                spec.task_id or "adhoc",
            )
            if tmp is not None:
                return tmp.name, tmp
            if spec.context.get("clone_required"):
                raise RuntimeExecutionError(
                    self.RUNTIME_ID, f"Could not clone {repo_url}; nothing was changed.", spec.task_id)
        # In a thread: git plus a full workspace copy froze the event loop.
        making = asyncio.ensure_future(
            asyncio.to_thread(self._create_worktree, base_workspace, spec.task_id or "adhoc"))
        try:
            return await asyncio.shield(making)
        except asyncio.CancelledError:
            # The thread goes on: wait for its folder, which nobody else knows about.
            await _finish_through_cancels(self._discard_workspace(making, base_workspace))
            raise

    async def _discard_workspace(self, making: "asyncio.Future", base_workspace: str) -> None:
        try:
            path, tmp = await making
        except Exception:  # noqa: BLE001 - nothing was made
            return
        await asyncio.to_thread(self._remove_worktree, base_workspace, path, tmp)

    @staticmethod
    def _create_worktree(
        workspace: str,
        task_id: str,
    ) -> "tuple[str, tempfile.TemporaryDirectory | None]":
        """Create an isolated execution context for a single task.

        Tries ``git worktree add`` first so the agent gets a full index and
        history without duplicating the object store.  Falls back to a plain
        ``tempfile.TemporaryDirectory`` copy when the workspace is not a git
        repo or worktree creation fails.

        Returns:
            (worktree_path, tmp_dir_or_None)
            tmp_dir is non-None only when we fell back to a plain copy.

        Raises:
            RuntimeExecutionError: when no private copy could be made. The task
            must not run in the shared workspace, which is the live app.
        """
        import logging as _logging
        _log = _logging.getLogger("qwen-proxy")

        task_slug = str(task_id).replace("/", "-")[:40]
        wt_path = os.path.join(tempfile.gettempdir(), f"llm-task-wt-{task_slug}")

        # Prune any stale worktree from a previous crash before adding a new one.
        if os.path.exists(wt_path):
            try:
                subprocess.run(  # nosec B603, B607 — constant git argv, list form, no shell
                    ["git", "worktree", "prune"],
                    cwd=workspace,
                    capture_output=True,
                    timeout=10,
                )
                shutil.rmtree(wt_path, ignore_errors=True)
            except Exception:
                pass

        try:
            result = subprocess.run(  # nosec B603, B607 — constant git argv, list form, no shell
                ["git", "worktree", "add", "--detach", wt_path, "HEAD"],
                cwd=workspace,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode == 0:
                claim(wt_path)
                _log.debug("Worktree created at %s for task %s", wt_path, task_id)
                return wt_path, None
            _log.debug(
                "git worktree add failed (%s): %s — using temp copy",
                result.returncode,
                result.stderr.strip(),
            )
        except Exception as exc:
            _log.debug("git worktree unavailable (%s) — using temp copy", exc)

        # Fallback: copy the workspace into a temporary directory.
        tmp = TaskDir(f"llm-task-copy-{task_slug}-")
        try:
            shutil.copytree(
                workspace,
                tmp.name,
                dirs_exist_ok=True,
                # Keep links as links: a dangling one no longer fails the copy,
                # and a link out of the workspace is not copied in as a file.
                symlinks=True,
                ignore=functools.partial(copy_ignore, workspace),
            )
        except Exception as exc:
            if not only_vanished_files(exc):
                _log.warning("Workspace copy failed: %s", str(exc)[:500])
                tmp.cleanup()
                raise RuntimeExecutionError(
                    "internal_agent", "could not make a private copy of the workspace", task_id) from exc
            _log.info("Some files were removed while the workspace was copied")
        _log.debug("Workspace copied to %s for task %s", tmp.name, task_id)
        # copytree gave the folder the workspace's age; startup cleanup goes by it.
        os.utime(tmp.name)
        git_baseline(tmp.name)
        return tmp.name, tmp

    async def _seed_sandbox(self, session: Any, spec: TaskSpec, worktree_path: str) -> None:
        """Give the sandbox the files the agent will edit: clone the repo, or tar the worktree."""
        if session is None:
            return
        repo_url = spec.context.get("repo_url")
        if repo_url:
            # Clone the real repo into the sandbox so the agent works
            # against the actual codebase, not an empty directory.
            try:
                base_branch = spec.context.get("base_branch", "main")
                github_token = spec.context.get("github_token", "")
                clone_url = repo_url
                if github_token and "github.com" in repo_url:
                    clone_url = repo_url.replace(
                        "https://", f"https://{github_token}@"
                    )
                await session.call_tool("clone_repo", {
                    "workspace_id": "default",
                    "repo_url": clone_url,
                    "branch": base_branch,
                })
                self._log.info(
                    "E2B: cloned %s (branch=%s) into sandbox for task %s",
                    repo_url, base_branch, spec.task_id,
                )
            except Exception as exc:
                self._log.warning(
                    "E2B clone_repo failed (falling back to seed_from_worktree): %s",
                    exc,
                )
                # Fall back to seeding from the host worktree
                try:
                    await session.seed_from_worktree(worktree_path)
                except Exception:
                    pass
        else:
            # No repo_url — seed from the host worktree (self-repo tasks
            # that didn't get repo_url injected, or pure analysis tasks).
            try:
                seeded = await session.seed_from_worktree(worktree_path)
                if not seeded:
                    self._log.warning(
                        "Sandbox seed failed for task %s: the agent will see an "
                        "empty workspace (list_files/search_code return nothing)",
                        spec.task_id,
                    )
            except Exception as exc:  # pragma: no cover - best-effort
                self._log.debug("E2B seed failed (best-effort): %s", exc)

    async def _extract_and_close(self, session: Any, worktree_path: str) -> None:
        """Copy the sandbox's edits back to the host worktree, then close the sandbox (best-effort)."""
        try:
            extracted = await session.extract_changes_to_worktree(worktree_path)
            if extracted:
                self._log.info(
                    "E2B: extracted %d changed files from sandbox to %s",
                    len(extracted), worktree_path,
                )
        except Exception as exc:  # pragma: no cover - best-effort
            self._log.debug("E2B extract failed (best-effort): %s", exc)
        # One close task, shielded: E2B's close() marks itself closed before it
        # awaits kill(), so a retry after a cancel would no-op. Finish this one.
        closing = asyncio.ensure_future(session.close())
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            while not closing.done():  # repeated cancels must not abandon the kill
                try:
                    await asyncio.shield(closing)
                except (Exception, asyncio.CancelledError):
                    pass
            raise
        except Exception:  # pragma: no cover - best-effort
            pass

    async def _remove_for_sure(self, base_workspace: str, worktree_path: str, tmp: Any) -> None:
        """Remove the folder even when cancelled while the removal still waits for a thread."""
        removing = asyncio.ensure_future(
            asyncio.to_thread(self._remove_worktree, base_workspace, worktree_path, tmp))
        try:
            await asyncio.shield(removing)
        except asyncio.CancelledError:
            await _finish_through_cancels(removing)
            raise

    async def _cleanup_failed_run(
        self,
        sync_harness: bool,
        worktree_path: str,
        base_workspace: str,
        harness_seeded: Any,
        worktree_tmp: Any,
        e2b_session: Any,
        removed: list[str] | None = None,
    ) -> None:
        """Persist harness state, drop the worktree and close the sandbox after a failed run.

        Each step runs even if an earlier one raises, and none of them replaces
        the run's own error: a malformed harness entry must not leak the
        worktree and sandbox, nor turn a cancellation into a ValueError.
        """
        try:
            if sync_harness:
                try:
                    await asyncio.to_thread(persist_spec, worktree_path, base_workspace, harness_seeded)
                except Exception:  # noqa: BLE001 — cleanup must continue
                    self._log.warning("harness persist failed during cleanup", exc_info=True)
            try:
                if removed is not None:
                    removed.append(worktree_path)
                await self._remove_for_sure(base_workspace, worktree_path, worktree_tmp)
            except Exception:  # noqa: BLE001 — cleanup must continue
                self._log.warning("worktree removal failed during cleanup", exc_info=True)
        finally:
            if e2b_session is not None:
                try:
                    await e2b_session.close()
                except Exception:  # pragma: no cover - best-effort
                    pass

    @staticmethod
    def _remove_worktree(
        workspace: str,
        worktree_path: str,
        tmp: "tempfile.TemporaryDirectory | None",
    ) -> None:
        """Clean up the worktree or temp copy created by ``_create_worktree``."""
        import logging as _logging
        _log = _logging.getLogger("qwen-proxy")

        if worktree_path == workspace:
            return  # used the original workspace — nothing to clean up

        if tmp is not None:
            try:
                tmp.cleanup()
            except Exception as exc:
                _log.warning("Task folder not removed, the regular cleanup will retry: %s", exc)
            return

        # Git worktree — remove via git first, then rmtree as a safety net.
        try:
            subprocess.run(  # nosec B603, B607 — constant git argv, list form, no shell
                ["git", "worktree", "remove", "--force", worktree_path],
                cwd=workspace,
                capture_output=True,
                timeout=10,
            )
        except Exception as exc:
            _log.debug("git worktree remove failed: %s", exc)
        try:
            remove_tree(worktree_path)
        except OSError as exc:
            _log.warning("Task folder not removed, the regular cleanup will retry: %s", exc)
        finally:
            release(worktree_path)
