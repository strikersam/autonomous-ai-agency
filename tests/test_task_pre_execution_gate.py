"""Pre-execution approval gate tests (Autonomy Charter Gate Matrix / P0).

A ``requires_approval`` task must NEVER be executed by the autonomous dispatcher
until a human approves it: the dispatcher parks it (no runtime call),
``approve_execution()`` re-queues it, and a rejection blocks it.
"""
from __future__ import annotations

import pytest

from tasks.models import Task, TaskStatus
from tasks.service import TaskExecutionCoordinator, TaskWorkflowService
from tasks.store import TaskStore


class _RecordingRuntimeManager:
    """Records whether execute() was ever reached; raises so we never need a
    full fake result (we only assert *whether* the gate let the task through)."""

    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, spec):
        self.calls += 1
        raise RuntimeError("reached runtime")


@pytest.fixture()
def store() -> TaskStore:
    return TaskStore()


@pytest.fixture()
def workflow(store: TaskStore) -> TaskWorkflowService:
    return TaskWorkflowService(store=store)


def _coordinator(store: TaskStore, rm: _RecordingRuntimeManager) -> TaskExecutionCoordinator:
    return TaskExecutionCoordinator(
        store=store,
        workflow=TaskWorkflowService(store=store),
        runtime_manager=rm,
        workspace_root="/tmp/workspace",  # nosec B108 - never written; the runtime stub raises before any file I/O
    )


@pytest.mark.asyncio
async def test_requires_approval_task_is_gated_not_executed(store):
    rm = _RecordingRuntimeManager()
    task = Task(
        owner_id="o@x.com",
        title="Deploy to production",
        requires_approval=True,
        pending_agent_run=True,
    )
    await store.create(task)

    updated = await _coordinator(store, rm).execute(task.task_id)

    assert rm.calls == 0, "runtime must NOT run for an unapproved requires_approval task"
    assert updated.execution_approved is False
    assert updated.pending_agent_run is False  # parked so the dispatcher won't re-pick it


@pytest.mark.asyncio
async def test_non_approval_task_runs_normally(store):
    rm = _RecordingRuntimeManager()
    task = Task(owner_id="o@x.com", title="Routine bugfix", requires_approval=False, pending_agent_run=True)
    await store.create(task)

    await _coordinator(store, rm).execute(task.task_id)

    assert rm.calls == 1  # no gate → reaches the runtime


@pytest.mark.asyncio
async def test_approve_execution_requeues_for_run(store, workflow):
    task = Task(owner_id="o@x.com", title="Deploy", requires_approval=True, pending_agent_run=False)
    await store.create(task)

    workflow.approve_execution(task, actor="boss@x.com", approved=True)

    assert task.execution_approved is True
    assert task.status is TaskStatus.IN_PROGRESS
    assert task.pending_agent_run is True


@pytest.mark.asyncio
async def test_approved_task_passes_the_gate(store):
    rm = _RecordingRuntimeManager()
    task = Task(
        owner_id="o@x.com",
        title="Deploy",
        requires_approval=True,
        execution_approved=True,  # already approved
        pending_agent_run=True,
    )
    await store.create(task)

    await _coordinator(store, rm).execute(task.task_id)

    assert rm.calls == 1, "an approved requires_approval task must reach the runtime"


@pytest.mark.asyncio
async def test_reject_execution_moves_to_wont_do(store, workflow):
    task = Task(owner_id="o@x.com", title="Deploy", requires_approval=True, pending_agent_run=True)
    await store.create(task)

    workflow.approve_execution(task, actor="boss@x.com", approved=False, reason="not now")

    # Rejection is a human decision, not a system failure — terminal WONT_DO,
    # never BLOCKED/FAILED (which the auto-retry + backlog machinery would sweep).
    assert task.execution_approved is False
    assert task.status is TaskStatus.WONT_DO
    assert task.pending_agent_run is False
    # WONT_DO is reopenable via Retry.
    workflow.retry(task, actor="boss@x.com")
    assert task.status in {TaskStatus.TODO, TaskStatus.IN_PROGRESS}


@pytest.mark.asyncio
async def test_outward_facing_task_is_auto_gated(store, monkeypatch):
    # An outward-facing autonomous task (deploys) never sets requires_approval,
    # so it must be promoted at dispatch and parked for the Telegram prompt.
    monkeypatch.setenv("AGENCY_GATE_OUTWARD_FACING", "true")
    rm = _RecordingRuntimeManager()
    task = Task(
        owner_id="o@x.com",
        title="Deploy to production",
        task_type="deploy",             # leaves the repo with no merge gate
        requires_approval=False,
        pending_agent_run=True,
    )
    await store.create(task)

    updated = await _coordinator(store, rm).execute(task.task_id)

    assert rm.calls == 0, "outward-facing task must NOT run before approval"
    assert updated.requires_approval is True     # promoted by the dispatcher
    assert updated.pending_agent_run is False     # parked at the gate


@pytest.mark.asyncio
async def test_internal_task_is_not_auto_gated(store, monkeypatch):
    # An internal task (research/scheduling) stays fully autonomous.
    monkeypatch.setenv("AGENCY_GATE_OUTWARD_FACING", "true")
    rm = _RecordingRuntimeManager()
    task = Task(
        owner_id="o@x.com",
        title="Scan trends",
        task_type="trend_scoping",       # internal → not gated
        requires_approval=False,
        pending_agent_run=True,
    )
    await store.create(task)

    await _coordinator(store, rm).execute(task.task_id)

    assert rm.calls == 1, "internal task must reach the runtime without a prompt"


@pytest.mark.asyncio
async def test_outward_facing_gate_respects_disable_flag(store, monkeypatch):
    monkeypatch.setenv("AGENCY_GATE_OUTWARD_FACING", "false")
    rm = _RecordingRuntimeManager()
    task = Task(
        owner_id="o@x.com",
        title="Deploy to production",
        task_type="deploy",
        requires_approval=False,
        pending_agent_run=True,
    )
    await store.create(task)

    await _coordinator(store, rm).execute(task.task_id)

    assert rm.calls == 1, "with the gate disabled, outward-facing tasks stay autonomous"


@pytest.mark.asyncio
@pytest.mark.parametrize("task_type", ["bug_fix", "issue_intake", "feature", "quick_note"])
async def test_pr_only_task_runs_without_pre_approval(store, monkeypatch, task_type):
    # PR-producing work is gated at merge (agents cannot merge or push to a
    # protected branch), so it must not also park before it runs.
    monkeypatch.setenv("AGENCY_GATE_OUTWARD_FACING", "true")
    rm = _RecordingRuntimeManager()
    task = Task(
        owner_id="o@x.com",
        title="Fix alert: provider timeout",
        task_type=task_type,
        tags=["alert-fix", "code-change", "pr-opened"],
        requires_approval=False,
        pending_agent_run=True,
    )
    await store.create(task)

    updated = await _coordinator(store, rm).execute(task.task_id)

    assert rm.calls == 1, "PR-only work must reach the runtime without a prompt"
    assert updated.requires_approval is False


def _sent_back(task):
    """The independent check at the end of the run found a defect."""
    from tasks.verification import TaskVerification, rework_or_park

    task.verification = TaskVerification(verdict="FAIL", verifier="reviewer", defects_found=["No receipt"])
    status, _, message = rework_or_park(task, "agent:a")
    TaskWorkflowService().transition(task, status, actor="agent:a", message=message, pending_agent_run=True)


def _blocked(task):
    task.status, task.pending_agent_run, task.updated_at = TaskStatus.BLOCKED, False, 1.0


def _interrupted(task):
    task.status, task.pending_agent_run, task.updated_at, task.started_at = TaskStatus.IN_PROGRESS, False, 1.0, 1.0


@pytest.mark.asyncio
@pytest.mark.parametrize("how", [_sent_back, _blocked, _interrupted])
@pytest.mark.parametrize("title, runs", [("Buy more credits for the API", 1), ("Fix the cart total", 2)])
async def test_a_purchase_runs_only_once_per_approval(store, workflow, how, title, runs):
    """Whatever queues it again, the run before may have paid already."""
    rm = _RecordingRuntimeManager()
    task = await store.create(Task(owner_id="o@x.com", title=title, agent_id="a", requires_approval=True))
    workflow.approve_execution(task, actor="boss@x.com")
    await store.update(task)
    await _coordinator(store, rm).execute(task.task_id)
    assert rm.calls == 1

    task = await store.get(task.task_id)
    how(task)
    store._mem[task.task_id] = task.model_dump(mode="json")
    if how is _interrupted:
        assert await store.reconcile_stranded_tasks() == 1
    elif how is _blocked:
        from tasks.dispatcher import TaskDispatcher

        await TaskDispatcher(workspace_root=".", store=store, coordinator=_coordinator(store, rm))._auto_retry_blocked()
    assert (await store.get(task.task_id)).pending_agent_run
    await _coordinator(store, rm).execute(task.task_id)
    assert rm.calls == runs

    if runs == 1:
        task = await store.get(task.task_id)
        assert task.requires_approval and not task.execution_approved and not task.pending_agent_run
        workflow.approve_execution(task, actor="boss@x.com")
        await store.update(task)
        await _coordinator(store, rm).execute(task.task_id)
        assert rm.calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("author", ["agent:a", "agent_4a117aa435edac28"])  # both forms are in use
async def test_a_report_about_paying_does_not_make_a_repair_a_purchase(store, workflow, author):
    from tasks.models import TaskComment

    rm = _RecordingRuntimeManager()
    task = await store.create(Task(owner_id="o@x.com", title="Fix the cart total", agent_id="a", requires_approval=True))
    workflow.approve_execution(task, actor="boss@x.com")
    await store.update(task)
    await _coordinator(store, rm).execute(task.task_id)
    task = await store.get(task.task_id)
    task.comments.append(TaskComment(author=author, body="Customers can pay with PayPal again."))
    workflow.retry(task, actor="system:dispatcher")
    await store.update(task)
    await _coordinator(store, rm).execute(task.task_id)
    assert rm.calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("author", ["agent:a", "agent_4a117aa435edac28"])  # both forms are in use
async def test_an_approval_does_not_cover_a_purchase_proposed_later(store, workflow, author):
    from tasks.models import TaskComment

    rm = _RecordingRuntimeManager()
    task = await store.create(Task(owner_id="o@x.com", title="Fix the cart total", agent_id="a", requires_approval=True))
    workflow.approve_execution(task, actor="boss@x.com")
    await store.update(task)
    await _coordinator(store, rm).execute(task.task_id)
    task = await store.get(task.task_id)
    task.comments.append(TaskComment(author=author, body="Next: buy the pro plan."))
    workflow.retry(task, actor="system:dispatcher")
    await store.update(task)
    for calls in (1, 2):  # asks again, and then runs once
        await _coordinator(store, rm).execute(task.task_id)
        task = await store.get(task.task_id)
        assert rm.calls == calls and bool(task.execution_approved) is (calls == 2)
        workflow.approve_execution(task, actor="boss@x.com")
        await store.update(task)


@pytest.mark.asyncio
@pytest.mark.parametrize("started, runs", [(False, 2), (True, 1)])
async def test_a_purchase_that_reached_no_runtime_needs_no_second_approval(store, workflow, started, runs):
    from runtimes.base import RuntimeUnavailableError

    class _Down(_RecordingRuntimeManager):
        async def execute(self, spec):
            self.calls += 1
            spec.started = started
            assert spec.run_once  # and no second runtime may take over
            raise RuntimeUnavailableError("*", "none is up")

    rm = _Down()
    task = await store.create(Task(owner_id="o@x.com", title="Buy a domain", agent_id="a", requires_approval=True))
    workflow.approve_execution(task, actor="boss@x.com")
    await store.update(task)
    for _ in range(2):
        await _coordinator(store, rm).execute(task.task_id)
    assert rm.calls == runs


@pytest.mark.asyncio
async def test_a_purchase_named_by_an_agent_before_the_approval_runs_only_once(store, workflow):
    from tasks.models import TaskComment

    rm = _RecordingRuntimeManager()
    task = await store.create(Task(owner_id="o@x.com", title="Adopt the Foo tool", agent_id="a", pending_agent_run=True))
    task.comments.append(TaskComment(author="agent:scout", body="USEFUL: buy the pro plan of the tool."))
    await store.update(task)
    for approved_runs in (0, 1):  # asked, approved, run, queued again: asked again
        await _coordinator(store, rm).execute(task.task_id)
        task = await store.get(task.task_id)
        assert rm.calls == approved_runs and task.requires_approval and not task.execution_approved
        workflow.approve_execution(task, actor="boss@x.com")
        await store.update(task)
        await _coordinator(store, rm).execute(task.task_id)
        task = await store.get(task.task_id)
        assert rm.calls == approved_runs + 1
        workflow.retry(task, actor="system:dispatcher")
        await store.update(task)


@pytest.mark.asyncio
async def test_a_run_that_failed_while_it_was_prepared_keeps_the_approval(store, workflow, monkeypatch):
    from tasks import service

    rm = _RecordingRuntimeManager()
    task = await store.create(Task(owner_id="o@x.com", title="Buy a domain", agent_id="a", requires_approval=True))
    workflow.approve_execution(task, actor="boss@x.com")
    await store.update(task)

    def broken(_text):
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(service, "classify_domain", broken)
        await _coordinator(store, rm).execute(task.task_id)
    assert rm.calls == 0
    task = await store.get(task.task_id)
    workflow.retry(task, actor="system:dispatcher")
    await store.update(task)
    await _coordinator(store, rm).execute(task.task_id)
    assert rm.calls == 1
