"""MCP 工具面与 11 个工具契约测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from agent_hub.domain import (
    Ack,
    AgentDescriptor,
    AgentPage,
    AgentRole,
    DecisionAnswer,
    DecisionSource,
    ErrorCode,
    ErrorEnvelope,
    LeadTriggerKind,
    PendingPage,
    PendingQuestion,
    PermissionAsk,
    PermissionDecision,
    QuestionAnswer,
    QuestionAsk,
    QuestionItem,
    QuestionKind,
    QuestionOption,
    RequestMeta,
    RuntimeKind,
    TaskFilter,
    TaskReceipt,
    TaskSpec,
    TaskState,
    TaskView,
    TaskWaitResult,
    UserTaskReceipt,
    WorkerProfile,
    add_seconds_ts,
    utc_now_ts,
)
from agent_hub.mcp_server.tools import TOOL_NAMES, TOOL_SPECS, McpToolSurface

_UNSET: Any = object()


async def _wait_until(predicate, limit_s: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + limit_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("条件等待超时")


def _deadline() -> str:
    return add_seconds_ts(utc_now_ts(), 3600)


def _make_surface(
    ledger: Any,
    registry: Any,
    scheduler: Any,
    worker_adapter: Any,
    audit_log: Any,
    profiles: tuple[WorkerProfile, ...],
    work_root: Path,
    *,
    profiles_provider: Any = _UNSET,
    allowed_workspace_roots: Any = _UNSET,
) -> McpToolSurface:
    provider = (lambda: profiles) if profiles_provider is _UNSET else profiles_provider
    roots = (str(work_root),) if allowed_workspace_roots is _UNSET else allowed_workspace_roots
    surface = McpToolSurface(
        ledger,
        registry,
        scheduler,
        worker_adapter,
        audit_log,
        profiles_provider=provider,
        allowed_workspace_roots=roots,
    )
    scheduler.set_wake_task(surface.wake_task)
    return surface


async def _call(
    surface: McpToolSurface,
    tool: str,
    args: dict[str, Any] | None = None,
    *,
    actor: str = "lead",
    role: AgentRole = AgentRole.LEAD,
    request_id: int | str = 1,
    client_request_id: str | None = None,
):
    return await surface.handle_tools_call(
        actor,
        role,
        tool,
        args or {},
        request_id,
        client_request_id=client_request_id,
    )


async def _open_user_task(surface: McpToolSurface, request: str = "完整用户任务", *, request_id: int = 1) -> int:
    result = await _call(surface, "user_task.open", {"request": request}, request_id=request_id)
    assert result.ok and isinstance(result.data, UserTaskReceipt)
    return result.data.user_task_id


def _assign_args(
    user_task_id: int,
    workspace: Path | str,
    *,
    worker: str = "worker-profile",
    capabilities: tuple[str, ...] = ("python",),
) -> dict[str, Any]:
    return {
        "user_task_id": user_task_id,
        "goal": "实现功能",
        "acceptance": "测试通过",
        "deadline": _deadline(),
        "workspace": str(workspace),
        "worker": worker,
        "capabilities": list(capabilities),
    }


async def test_tool_catalog_schemas_and_protocol(scheduler_stack, audit_log, profiles, work_root) -> None:
    ledger, registry, scheduler, fake_worker, _fake_lead, _woken = scheduler_stack
    surface = _make_surface(ledger, registry, scheduler, fake_worker, audit_log, profiles, work_root)

    tools = surface.tools_list()
    assert [item["name"] for item in tools] == list(TOOL_NAMES)
    assert len(TOOL_SPECS) == 11

    specs = {spec.name: spec for spec in TOOL_SPECS}
    assign_schema = specs["task.assign"].input_schema
    assert "workspace" in assign_schema["properties"]
    assert "workspace" in assign_schema["required"]
    assert set(assign_schema["required"]) == {
        "user_task_id",
        "goal",
        "acceptance",
        "deadline",
        "workspace",
        "worker",
    }

    answer_schema = specs["ask.answer"].input_schema
    assert answer_schema["required"] == ["question_id", "source"]
    assert answer_schema["properties"]["decision"]["type"] == ["string", "null"]
    assert answer_schema["properties"]["answers"]["type"] == "array"
    assert answer_schema["properties"]["answers"]["items"]["required"] == ["id"]

    pending_description = specs["ask.pending"].description
    assert "权限" in pending_description and "提问" in pending_description
    assert "elicitation" not in pending_description.lower()

    assert specs["agent.list"].roles == (AgentRole.LEAD, AgentRole.WORKER)
    assert specs["task.complete"].roles == (AgentRole.WORKER,)

    initialized = surface.handle_initialize({"protocolVersion": "2025-06-18"})
    assert initialized["protocolVersion"] == "2025-06-18"
    assert initialized["serverInfo"]["name"] == "alpaca_agent_hub"
    assert initialized["capabilities"] == {"tools": {"listChanged": False}}
    wrapped = surface.initialize_handler({"params": {"protocolVersion": "2024-11-05"}})
    assert wrapped["protocolVersion"] == "2024-11-05"


async def test_role_matrix_denies_forbidden_calls(scheduler_stack, audit_log, profiles, work_root) -> None:
    ledger, registry, scheduler, fake_worker, _fake_lead, _woken = scheduler_stack
    surface = _make_surface(ledger, registry, scheduler, fake_worker, audit_log, profiles, work_root)

    denied_for_worker = (
        "user_task.open",
        "task.assign",
        "task.list",
        "task.cancel",
        "task.wait",
        "user_task.finish",
        "ask.pending",
        "ask.answer",
    )
    for index, tool in enumerate(denied_for_worker, start=1):
        result = await _call(surface, tool, {}, actor="worker-a", role=AgentRole.WORKER, request_id=index)
        assert result.ok is False
        assert result.error is not None and result.error.code is ErrorCode.DENIED

    lead_complete = await _call(surface, "task.complete", {}, actor="lead", role=AgentRole.LEAD, request_id=100)
    assert lead_complete.ok is False
    assert lead_complete.error is not None and lead_complete.error.code is ErrorCode.DENIED

    worker_list = await _call(surface, "agent.list", {}, actor="worker-a", role=AgentRole.WORKER, request_id=101)
    assert worker_list.ok and isinstance(worker_list.data, AgentPage)

    worker_status = await _call(
        surface,
        "task.status",
        {"task_id": 999},
        actor="worker-a",
        role=AgentRole.WORKER,
        request_id=102,
    )
    assert worker_status.ok is False
    assert worker_status.error is not None and worker_status.error.code is ErrorCode.NOT_FOUND


async def test_agent_list_uses_injected_profiles_provider(scheduler_stack, audit_log, profiles, work_root) -> None:
    ledger, registry, scheduler, fake_worker, _fake_lead, _woken = scheduler_stack
    surface = _make_surface(ledger, registry, scheduler, fake_worker, audit_log, profiles, work_root)

    ack = registry.register(
        AgentDescriptor(
            agent_id="worker-a",
            profile="worker-profile",
            runtime=RuntimeKind.DSH,
            workspace=str(work_root),
            updated_at=utc_now_ts(),
            capabilities=("python",),
            session_id="s-1",
        ),
        RequestMeta(trace_id="reg", actor="hub"),
    )
    assert ack.ok

    listed = await _call(surface, "agent.list", {})
    assert listed.ok and isinstance(listed.data, AgentPage)
    assert listed.data.profiles == profiles
    assert [agent.agent_id for agent in listed.data.agents] == ["worker-a"]

    filtered = await _call(surface, "agent.list", {"capability": "review"})
    assert filtered.ok and filtered.data.agents == ()
    assert filtered.data.profiles == profiles

    invalid_capability = await _call(surface, "agent.list", {"capability": 123})
    assert invalid_capability.ok is False
    assert invalid_capability.error is not None and invalid_capability.error.code is ErrorCode.INVALID_ARGUMENT

    no_provider = _make_surface(
        ledger,
        registry,
        scheduler,
        fake_worker,
        audit_log,
        profiles,
        work_root,
        profiles_provider=None,
    )
    without_profiles = await _call(no_provider, "agent.list", {})
    assert without_profiles.ok and without_profiles.data.profiles == ()

    def _raise_provider() -> tuple[WorkerProfile, ...]:
        raise RuntimeError("profile directory unavailable")

    broken = _make_surface(
        ledger,
        registry,
        scheduler,
        fake_worker,
        audit_log,
        profiles,
        work_root,
        profiles_provider=_raise_provider,
    )
    failed = await _call(broken, "agent.list", {})
    assert failed.ok is False
    assert failed.error is not None and failed.error.code is ErrorCode.UNAVAILABLE


async def test_task_assign_validates_workspace(scheduler_stack, audit_log, profiles, work_root, tmp_path) -> None:
    ledger, registry, scheduler, fake_worker, _fake_lead, _woken = scheduler_stack
    surface = _make_surface(ledger, registry, scheduler, fake_worker, audit_log, profiles, work_root)
    user_task_id = await _open_user_task(surface)

    valid_workspace = work_root / "project"
    valid_workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    file_path = work_root / "file.txt"
    file_path.write_text("x", encoding="utf-8")
    escape = work_root / "escape"
    escape.symlink_to(outside, target_is_directory=True)

    base = _assign_args(user_task_id, valid_workspace)
    missing = dict(base)
    missing.pop("workspace")
    invalid_cases = [
        missing,
        {**base, "workspace": 123},
        {**base, "workspace": ""},
        {**base, "workspace": "relative/path"},
        {**base, "workspace": str(work_root / "missing")},
        {**base, "workspace": str(file_path)},
        {**base, "workspace": str(outside)},
        {**base, "workspace": str(escape)},
    ]
    for index, args in enumerate(invalid_cases, start=1):
        result = await _call(surface, "task.assign", args, request_id=index)
        assert result.ok is False
        assert result.error is not None and result.error.code is ErrorCode.INVALID_ARGUMENT

    overlong = await _call(
        surface,
        "task.assign",
        {**base, "workspace": "/" + "a" * 4096},
        request_id=50,
    )
    assert overlong.ok is False
    assert overlong.error is not None and overlong.error.code is ErrorCode.INVALID_ARGUMENT
    assert "4096" in overlong.error.message
    assert ledger.page(TaskFilter(user_task_id=user_task_id)).tasks == ()

    assigned = await _call(surface, "task.assign", base, request_id=100)
    assert assigned.ok and isinstance(assigned.data, TaskReceipt)
    assert assigned.data.accepted is True
    task = ledger.task(assigned.data.task_id)
    assert task is not None
    assert task.spec.workspace == str(valid_workspace)
    assert task.spec.worker == "worker-profile"
    assert task.spec.capabilities == ("python",)


async def test_full_tool_flow(scheduler_stack, audit_log, profiles, work_root) -> None:
    ledger, registry, scheduler, fake_worker, fake_lead, _woken = scheduler_stack
    workspace = work_root / "project"
    workspace.mkdir()
    surface = _make_surface(ledger, registry, scheduler, fake_worker, audit_log, profiles, work_root)

    opened = await _call(
        surface,
        "user_task.open",
        {"request": "完整用户任务"},
        request_id=1,
        client_request_id="open-1",
    )
    assert opened.ok and isinstance(opened.data, UserTaskReceipt)
    user_task_id = opened.data.user_task_id
    duplicate = await _call(
        surface,
        "user_task.open",
        {"request": "完整用户任务"},
        request_id=2,
        client_request_id="open-1",
    )
    assert duplicate == opened
    conflict = await _call(
        surface,
        "user_task.open",
        {"request": "不同参数"},
        request_id=3,
        client_request_id="open-1",
    )
    assert conflict.ok is False
    assert conflict.error is not None and conflict.error.code is ErrorCode.CONFLICT

    denied = await _call(
        surface,
        "user_task.open",
        {"request": "x"},
        actor="worker-a",
        role=AgentRole.WORKER,
        request_id=4,
    )
    assert denied.ok is False
    assert denied.error is not None and denied.error.code is ErrorCode.DENIED

    listed = await _call(surface, "agent.list", {}, request_id=5)
    assert listed.ok and isinstance(listed.data, AgentPage)
    assert listed.data.profiles == profiles
    assert listed.data.agents == ()

    worker_listed = await _call(
        surface,
        "agent.list",
        {},
        actor="worker-a",
        role=AgentRole.WORKER,
        request_id=6,
    )
    assert worker_listed.ok

    assign_args = _assign_args(user_task_id, workspace)
    assigned = await _call(
        surface,
        "task.assign",
        assign_args,
        request_id=7,
        client_request_id="assign-1",
    )
    assert assigned.ok and isinstance(assigned.data, TaskReceipt)
    assert assigned.data.accepted is True
    assert assigned.data.state is TaskState.QUEUED
    task_id = assigned.data.task_id

    repeated = await _call(
        surface,
        "task.assign",
        assign_args,
        request_id=8,
        client_request_id="assign-1",
    )
    assert repeated == assigned
    assert len(ledger.page(TaskFilter(user_task_id=user_task_id)).tasks) == 1

    conflicting_assign = await _call(
        surface,
        "task.assign",
        {**assign_args, "goal": "另一个目标"},
        request_id=9,
        client_request_id="assign-1",
    )
    assert conflicting_assign.ok is False
    assert conflicting_assign.error is not None and conflicting_assign.error.code is ErrorCode.CONFLICT

    await _wait_until(lambda: ledger.task(task_id).state is TaskState.RUNNING)
    task = ledger.task(task_id)
    assert task is not None and task.assignee is not None
    worker_id = task.assignee

    by_capability = await _call(surface, "agent.list", {"capability": "python"}, request_id=10)
    assert by_capability.ok and isinstance(by_capability.data, AgentPage)
    assert [agent.agent_id for agent in by_capability.data.agents] == [worker_id]
    descriptor = by_capability.data.agents[0]
    assert descriptor.profile == "worker-profile"
    assert descriptor.runtime is RuntimeKind.DSH
    assert descriptor.workspace == str(workspace)
    assert descriptor.hibernated is False
    assert by_capability.data.profiles == profiles

    status = await _call(
        surface,
        "task.status",
        {"task_id": task_id},
        actor=worker_id,
        role=AgentRole.WORKER,
        request_id=11,
    )
    assert status.ok and isinstance(status.data, TaskView)
    assert status.data.task.spec.workspace == str(workspace)
    assert status.data.task.assignee == worker_id

    lead_status = await _call(surface, "task.status", {"task_id": task_id}, request_id=12)
    assert lead_status.ok and isinstance(lead_status.data, TaskView)

    other_status = await _call(
        surface,
        "task.status",
        {"task_id": task_id},
        actor="someone-else",
        role=AgentRole.WORKER,
        request_id=13,
    )
    assert other_status.ok is False
    assert other_status.error is not None and other_status.error.code is ErrorCode.NOT_FOUND

    waiting = asyncio.create_task(_call(surface, "task.wait", {"task_id": task_id, "timeout_s": 5}, request_id=14))
    await _wait_until(lambda: task_id in surface._waits)

    wrong_holder = await _call(
        surface,
        "task.complete",
        {"task_id": task_id, "summary": "完成"},
        actor="someone-else",
        role=AgentRole.WORKER,
        request_id=15,
    )
    assert wrong_holder.ok is False
    assert wrong_holder.error is not None and wrong_holder.error.code is ErrorCode.CONFLICT

    completed = await _call(
        surface,
        "task.complete",
        {
            "task_id": task_id,
            "summary": "完成",
            "refs": ["commit:1"],
            "usage": {"tokens": 2},
        },
        actor=worker_id,
        role=AgentRole.WORKER,
        request_id=16,
    )
    assert completed.ok and completed.data is None
    assert ledger.task(task_id).state is TaskState.DONE
    result = ledger.result(task_id)
    assert result is not None
    assert result.summary == "完成"
    assert result.refs == ("commit:1",)
    assert result.usage == {"tokens": 2}
    await _wait_until(lambda: len(fake_lead.notices) == 1)
    assert fake_lead.notices[0].kind is LeadTriggerKind.TASK_DONE

    waited = await waiting
    assert waited.ok and isinstance(waited.data, TaskWaitResult)
    assert waited.data.timed_out is False
    assert waited.data.result is not None and waited.data.result.summary == "完成"

    terminal_wait = await _call(
        surface,
        "task.wait",
        {"task_id": task_id, "timeout_s": 5},
        request_id=17,
    )
    assert terminal_wait.ok and isinstance(terminal_wait.data, TaskWaitResult)
    assert terminal_wait.data.timed_out is False
    assert terminal_wait.data.result is not None

    repeat_complete = await _call(
        surface,
        "task.complete",
        {"task_id": task_id, "summary": "完成"},
        actor=worker_id,
        role=AgentRole.WORKER,
        request_id=18,
    )
    assert repeat_complete.ok

    page = await _call(
        surface,
        "task.list",
        {"user_task_id": user_task_id},
        request_id=19,
    )
    assert page.ok
    assert [item.task_id for item in page.data.tasks] == [task_id]
    assert page.data.tasks[0].spec.workspace == str(workspace)

    finished = await _call(
        surface,
        "user_task.finish",
        {"user_task_id": user_task_id, "outcome": "done"},
        request_id=20,
    )
    assert finished.ok and finished.data is None
    again = await _call(
        surface,
        "user_task.finish",
        {"user_task_id": user_task_id, "outcome": "done"},
        request_id=21,
    )
    assert again.ok
    opposite = await _call(
        surface,
        "user_task.finish",
        {"user_task_id": user_task_id, "outcome": "cancelled"},
        request_id=22,
    )
    assert opposite.ok is False
    assert opposite.error is not None and opposite.error.code is ErrorCode.CONFLICT


async def test_task_wait_timeout_and_cancel(scheduler_stack, audit_log, profiles, work_root) -> None:
    ledger, registry, scheduler, fake_worker, fake_lead, _woken = scheduler_stack
    surface = _make_surface(ledger, registry, scheduler, fake_worker, audit_log, profiles, work_root)

    invalid_wait = await _call(surface, "task.wait", {"task_id": 0}, request_id=1)
    assert invalid_wait.ok is False
    assert invalid_wait.error is not None and invalid_wait.error.code is ErrorCode.INVALID_ARGUMENT
    missing_wait = await _call(surface, "task.wait", {"task_id": 999}, request_id=2)
    assert missing_wait.ok is False
    assert missing_wait.error is not None and missing_wait.error.code is ErrorCode.NOT_FOUND

    meta = RequestMeta(trace_id="t", actor="lead")
    user_task = ledger.open_user_task("等待任务", meta)
    task = ledger.create_task(
        user_task.user_task_id,
        TaskSpec(
            goal="g",
            acceptance="a",
            deadline=_deadline(),
            workspace=str(work_root),
            worker="worker-profile",
            capabilities=("python",),
        ),
        meta,
    )

    waiting = asyncio.create_task(
        _call(surface, "task.wait", {"task_id": task.task_id, "timeout_s": 5}, request_id=201)
    )
    await _wait_until(lambda: task.task_id in surface._waits)
    second = await _call(
        surface,
        "task.wait",
        {"task_id": task.task_id, "timeout_s": 1},
        request_id=202,
    )
    assert second.ok is False
    assert second.error is not None and second.error.code is ErrorCode.CONFLICT
    surface.handle_cancel(201)
    result = await waiting
    assert result.ok and isinstance(result.data, TaskWaitResult)
    assert result.data.timed_out is True
    assert result.data.task.task.task_id == task.task_id

    submitted = await scheduler.submit(task, meta)
    assert submitted.accepted is True
    await _wait_until(lambda: ledger.task(task.task_id).state is TaskState.RUNNING)

    cancelled = await _call(
        surface,
        "task.cancel",
        {"task_id": task.task_id, "reason": "不需要了"},
        request_id=203,
    )
    assert cancelled.ok and cancelled.data is None
    assert ledger.task(task.task_id).state is TaskState.CANCELLED
    await _wait_until(lambda: len(fake_lead.notices) == 1)
    assert fake_lead.notices[0].kind is LeadTriggerKind.TASK_CANCELLED

    repeat_cancel = await _call(
        surface,
        "task.cancel",
        {"task_id": task.task_id, "reason": "不需要了"},
        request_id=204,
    )
    assert repeat_cancel.ok is False
    assert repeat_cancel.error is not None and repeat_cancel.error.code is ErrorCode.CONFLICT

    missing_cancel = await _call(
        surface,
        "task.cancel",
        {"task_id": 999, "reason": "x"},
        request_id=205,
    )
    assert missing_cancel.ok is False
    assert missing_cancel.error is not None and missing_cancel.error.code is ErrorCode.NOT_FOUND

    long_reason = await _call(
        surface,
        "task.cancel",
        {"task_id": task.task_id, "reason": "x" * 513},
        request_id=206,
    )
    assert long_reason.ok is False
    assert long_reason.error is not None and long_reason.error.code is ErrorCode.INVALID_ARGUMENT


async def test_task_and_user_task_errors(scheduler_stack, audit_log, profiles, work_root) -> None:
    ledger, registry, scheduler, fake_worker, _fake_lead, _woken = scheduler_stack
    surface = _make_surface(ledger, registry, scheduler, fake_worker, audit_log, profiles, work_root)

    empty_open = await _call(surface, "user_task.open", {"request": ""}, request_id=1)
    assert empty_open.ok is False
    assert empty_open.error is not None and empty_open.error.code is ErrorCode.INVALID_ARGUMENT

    missing_user_task = await _call(
        surface,
        "task.assign",
        _assign_args(9999, work_root),
        request_id=2,
    )
    assert missing_user_task.ok is False
    assert missing_user_task.error is not None and missing_user_task.error.code is ErrorCode.NOT_FOUND

    active_user_task_id = await _open_user_task(surface, "活动任务", request_id=3)
    meta = RequestMeta(trace_id="t", actor="lead")
    active_task = ledger.create_task(
        active_user_task_id,
        TaskSpec(
            goal="g",
            acceptance="a",
            deadline=_deadline(),
            workspace=str(work_root),
            worker="worker-profile",
            capabilities=("python",),
        ),
        meta,
    )

    conflict_finish = await _call(
        surface,
        "user_task.finish",
        {"user_task_id": active_user_task_id, "outcome": "done"},
        request_id=4,
    )
    assert conflict_finish.ok is False
    assert conflict_finish.error is not None and conflict_finish.error.code is ErrorCode.CONFLICT

    invalid_outcome = await _call(
        surface,
        "user_task.finish",
        {"user_task_id": active_user_task_id, "outcome": "open"},
        request_id=5,
    )
    assert invalid_outcome.ok is False
    assert invalid_outcome.error is not None and invalid_outcome.error.code is ErrorCode.INVALID_ARGUMENT

    missing_finish = await _call(
        surface,
        "user_task.finish",
        {"user_task_id": 9999, "outcome": "done"},
        request_id=6,
    )
    assert missing_finish.ok is False
    assert missing_finish.error is not None and missing_finish.error.code is ErrorCode.NOT_FOUND

    missing_complete = await _call(
        surface,
        "task.complete",
        {"task_id": 9999, "summary": "x"},
        actor="worker-a",
        role=AgentRole.WORKER,
        request_id=7,
    )
    assert missing_complete.ok is False
    assert missing_complete.error is not None and missing_complete.error.code is ErrorCode.NOT_FOUND

    wrong_holder = await _call(
        surface,
        "task.complete",
        {"task_id": active_task.task_id, "summary": "x"},
        actor="worker-a",
        role=AgentRole.WORKER,
        request_id=8,
    )
    assert wrong_holder.ok is False
    assert wrong_holder.error is not None and wrong_holder.error.code is ErrorCode.CONFLICT

    long_summary = await _call(
        surface,
        "task.complete",
        {"task_id": active_task.task_id, "summary": "x" * (16 * 1024 + 1)},
        actor="worker-a",
        role=AgentRole.WORKER,
        request_id=9,
    )
    assert long_summary.ok is False
    assert long_summary.error is not None and long_summary.error.code is ErrorCode.INVALID_ARGUMENT

    too_many_refs = await _call(
        surface,
        "task.complete",
        {"task_id": active_task.task_id, "summary": "x", "refs": ["r"] * 33},
        actor="worker-a",
        role=AgentRole.WORKER,
        request_id=10,
    )
    assert too_many_refs.ok is False
    assert too_many_refs.error is not None and too_many_refs.error.code is ErrorCode.INVALID_ARGUMENT

    invalid_status = await _call(surface, "task.status", {"task_id": 0}, request_id=11)
    assert invalid_status.ok is False
    assert invalid_status.error is not None and invalid_status.error.code is ErrorCode.INVALID_ARGUMENT
    missing_status = await _call(surface, "task.status", {"task_id": 9999}, request_id=12)
    assert missing_status.ok is False
    assert missing_status.error is not None and missing_status.error.code is ErrorCode.NOT_FOUND

    bad_limit = await _call(surface, "task.list", {"limit": 0}, request_id=13)
    assert bad_limit.ok is False
    assert bad_limit.error is not None and bad_limit.error.code is ErrorCode.INVALID_ARGUMENT
    bad_state = await _call(surface, "task.list", {"state": "bogus"}, request_id=14)
    assert bad_state.ok is False
    assert bad_state.error is not None and bad_state.error.code is ErrorCode.INVALID_ARGUMENT
    bad_user_task = await _call(surface, "task.list", {"user_task_id": 0}, request_id=15)
    assert bad_user_task.ok is False
    assert bad_user_task.error is not None and bad_user_task.error.code is ErrorCode.INVALID_ARGUMENT

    closed_user_task_id = await _open_user_task(surface, "已完成任务", request_id=16)
    closed = await _call(
        surface,
        "user_task.finish",
        {"user_task_id": closed_user_task_id, "outcome": "done"},
        request_id=17,
    )
    assert closed.ok
    assign_closed = await _call(
        surface,
        "task.assign",
        _assign_args(closed_user_task_id, work_root),
        request_id=18,
    )
    assert assign_closed.ok is False
    assert assign_closed.error is not None and assign_closed.error.code is ErrorCode.CONFLICT


async def test_ask_pending_and_answer_shapes(scheduler_stack, audit_log, profiles, work_root, monkeypatch) -> None:
    ledger, registry, scheduler, fake_worker, _fake_lead, _woken = scheduler_stack
    surface = _make_surface(ledger, registry, scheduler, fake_worker, audit_log, profiles, work_root)

    permission = PermissionAsk(
        question_id="q-perm",
        task_id=1,
        agent_id="w-1",
        tool="bash",
        options=(
            PermissionDecision.ALLOW_ONCE,
            PermissionDecision.ALLOW_ALWAYS,
            PermissionDecision.REJECT,
        ),
        expires_at="2099-01-01T00:00:00.000Z",
        command="ls",
        paths=("/tmp/x",),
    )
    question = QuestionAsk(
        question_id="q-ask",
        task_id=2,
        agent_id="w-2",
        questions=(
            QuestionItem(
                id="q1",
                text="选一个",
                header="工具",
                options=(
                    QuestionOption(label="A", description="选项 A"),
                    QuestionOption(label="B"),
                ),
            ),
            QuestionItem(
                id="q2",
                text="多选",
                options=(QuestionOption(label="A"), QuestionOption(label="B")),
                multi_select=True,
            ),
        ),
        expires_at="2099-01-01T00:00:00.000Z",
    )
    page = PendingPage(
        questions=(
            PendingQuestion(kind=QuestionKind.PERMISSION, remaining_s=15, permission=permission),
            PendingQuestion(kind=QuestionKind.QUESTION, remaining_s=20, question=question),
        )
    )
    fake_worker.pending_page = page
    pending_calls: list[int | None] = []

    def pending_spy(task_id: int | None = None) -> PendingPage:
        pending_calls.append(task_id)
        return fake_worker.pending_page

    monkeypatch.setattr(fake_worker, "pending", pending_spy)

    pending = await _call(surface, "ask.pending", {}, request_id=1)
    assert pending.ok and isinstance(pending.data, PendingPage)
    assert pending.data.questions == page.questions
    filtered = await _call(surface, "ask.pending", {"task_id": 1}, request_id=2)
    assert filtered.ok and filtered.data.questions == page.questions
    assert pending_calls == [None, 1]

    invalid_pending = await _call(surface, "ask.pending", {"task_id": 0}, request_id=3)
    assert invalid_pending.ok is False
    assert invalid_pending.error is not None and invalid_pending.error.code is ErrorCode.INVALID_ARGUMENT

    permission_result = await _call(
        surface,
        "ask.answer",
        {
            "question_id": "q-perm",
            "decision": "allow_once",
            "text": "可以",
            "source": "lead",
        },
        request_id=4,
    )
    assert permission_result.ok and permission_result.data is None
    assert len(fake_worker.resolves) == 1
    question_id, answer = fake_worker.resolves[-1]
    assert question_id == "q-perm"
    assert answer == DecisionAnswer(
        question_id="q-perm",
        source=DecisionSource.LEAD,
        decision=PermissionDecision.ALLOW_ONCE,
        answers=(),
        text="可以",
    )

    reject_result = await _call(
        surface,
        "ask.answer",
        {"question_id": "q-perm", "decision": "reject", "source": "user"},
        request_id=5,
    )
    assert reject_result.ok
    question_id, answer = fake_worker.resolves[-1]
    assert question_id == "q-perm"
    assert answer.source is DecisionSource.USER
    assert answer.decision is PermissionDecision.REJECT
    assert answer.text == ""
    assert answer.answers == ()

    answers_result = await _call(
        surface,
        "ask.answer",
        {
            "question_id": "q-ask",
            "answers": [
                {"id": "q1", "selected": ["A"], "custom": "补充"},
                {"id": "q2", "selected": []},
            ],
            "text": "更多",
            "source": "user",
        },
        request_id=6,
    )
    assert answers_result.ok
    question_id, answer = fake_worker.resolves[-1]
    assert question_id == "q-ask"
    assert answer == DecisionAnswer(
        question_id="q-ask",
        source=DecisionSource.USER,
        decision=None,
        answers=(
            QuestionAnswer(id="q1", selected=("A",), custom="补充"),
            QuestionAnswer(id="q2", selected=(), custom=None),
        ),
        text="更多",
    )

    before_invalid = len(fake_worker.resolves)
    invalid_cases = [
        {"source": "lead", "decision": "allow_once"},
        {"question_id": "q", "decision": "allow_once"},
        {"question_id": "q", "source": "rule", "decision": "allow_once"},
        {"question_id": "", "source": "lead", "decision": "reject"},
        {"question_id": "q", "source": "lead", "decision": "maybe"},
        {"question_id": "q", "source": "lead", "decision": 1},
        {"question_id": "q", "source": "lead", "decision": "allow_once", "answers": [{"id": "q1"}]},
        {"question_id": "q", "source": "lead", "answers": "not-a-list"},
        {"question_id": "q", "source": "lead", "answers": ["not-an-object"]},
        {"question_id": "q", "source": "lead", "answers": [{"id": ""}]},
        {"question_id": "q", "source": "lead", "answers": [{"id": "q1", "selected": "A"}]},
        {"question_id": "q", "source": "lead", "answers": [{"id": "q1", "selected": [1]}]},
        {"question_id": "q", "source": "lead", "answers": [{"id": "q1", "custom": 1}]},
        {"question_id": "q", "source": "lead", "answers": [{"id": "q1", "custom": "x" * 2049}]},
        {"question_id": "q", "source": "lead", "decision": "reject", "text": "x" * 4097},
    ]
    for index, args in enumerate(invalid_cases, start=10):
        result = await _call(surface, "ask.answer", args, request_id=index)
        assert result.ok is False
        assert result.error is not None and result.error.code is ErrorCode.INVALID_ARGUMENT
    assert len(fake_worker.resolves) == before_invalid

    fake_worker.resolve_ack = Ack(ok=False, error=ErrorEnvelope(ErrorCode.CONFLICT, "问题已答"))
    conflict_answer = await _call(
        surface,
        "ask.answer",
        {"question_id": "q-perm", "decision": "reject", "source": "lead"},
        request_id=30,
    )
    assert conflict_answer.ok is False
    assert conflict_answer.error is not None and conflict_answer.error.code is ErrorCode.CONFLICT

    fake_worker.resolve_ack = Ack(ok=False, error=None)
    failed_answer = await _call(
        surface,
        "ask.answer",
        {"question_id": "q-perm", "decision": "reject", "source": "lead"},
        request_id=31,
    )
    assert failed_answer.ok is False
    assert failed_answer.error is not None and failed_answer.error.code is ErrorCode.INTERNAL
