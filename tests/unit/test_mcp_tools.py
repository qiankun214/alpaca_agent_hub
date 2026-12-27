"""MCP 工具面与 11 个工具契约测试。"""

from __future__ import annotations

import asyncio

from agent_hub.domain import (
    Ack,
    AgentPage,
    AgentRole,
    ErrorCode,
    PendingPage,
    PendingQuestion,
    PermissionAsk,
    PermissionDecision,
    QuestionKind,
    RequestMeta,
    TaskReceipt,
    TaskState,
    TaskWaitResult,
    UserTaskReceipt,
)
from agent_hub.mcp_server.tools import McpToolSurface


async def _wait_until(predicate, limit_s: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + limit_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("条件等待超时")


async def test_full_tool_flow(scheduler_stack, audit_log) -> None:
    ledger, registry, scheduler, fake_acp, _woken = scheduler_stack
    surface = McpToolSurface(ledger, registry, scheduler, fake_acp, audit_log)

    opened = await surface.handle_tools_call(
        "lead",
        AgentRole.LEAD,
        "user_task.open",
        {"request": "完整用户任务"},
        1,
        client_request_id="open-1",
    )
    assert opened.ok and isinstance(opened.data, UserTaskReceipt)
    user_task_id = opened.data.user_task_id
    duplicate = await surface.handle_tools_call(
        "lead",
        AgentRole.LEAD,
        "user_task.open",
        {"request": "完整用户任务"},
        2,
        client_request_id="open-1",
    )
    assert duplicate == opened
    conflict = await surface.handle_tools_call(
        "lead",
        AgentRole.LEAD,
        "user_task.open",
        {"request": "不同参数"},
        3,
        client_request_id="open-1",
    )
    assert conflict.ok is False and conflict.error.code is ErrorCode.CONFLICT

    denied = await surface.handle_tools_call("worker-a", AgentRole.WORKER, "user_task.open", {"request": "x"}, 4)
    assert denied.error.code is ErrorCode.DENIED

    listed = await surface.handle_tools_call("lead", AgentRole.LEAD, "agent.list", {}, 5)
    assert listed.ok and isinstance(listed.data, AgentPage)
    assert [item.name for item in listed.data.profiles] == ["worker-profile"]

    assigned = await surface.handle_tools_call(
        "lead",
        AgentRole.LEAD,
        "task.assign",
        {
            "user_task_id": user_task_id,
            "goal": "实现",
            "acceptance": "测试",
            "deadline": "2099-01-01T00:00:00.000Z",
            "worker": "worker-profile",
            "capabilities": ["python"],
        },
        6,
    )
    assert assigned.ok and isinstance(assigned.data, TaskReceipt)
    task_id = assigned.data.task_id
    await _wait_until(lambda: ledger.task(task_id).state is TaskState.RUNNING)
    task = ledger.task(task_id)
    assert task.assignee is not None

    status = await surface.handle_tools_call(task.assignee, AgentRole.WORKER, "task.status", {"task_id": task_id}, 7)
    assert status.ok
    other_status = await surface.handle_tools_call(
        "someone-else", AgentRole.WORKER, "task.status", {"task_id": task_id}, 8
    )
    assert other_status.error.code is ErrorCode.NOT_FOUND

    completed = await surface.handle_tools_call(
        task.assignee,
        AgentRole.WORKER,
        "task.complete",
        {"task_id": task_id, "summary": "完成", "refs": ["commit:1"], "usage": {"tokens": 2}},
        9,
    )
    assert completed.ok
    await _wait_until(lambda: ledger.task(task_id).state is TaskState.DONE)
    await _wait_until(lambda: len(fake_acp.notices) == 1)

    waited = await surface.handle_tools_call(
        "lead", AgentRole.LEAD, "task.wait", {"task_id": task_id, "timeout_s": 5}, 10
    )
    assert waited.ok and isinstance(waited.data, TaskWaitResult)
    assert waited.data.timed_out is False and waited.data.result is not None

    page = await surface.handle_tools_call("lead", AgentRole.LEAD, "task.list", {"user_task_id": user_task_id}, 11)
    assert page.ok and len(page.data.tasks) == 1

    finished = await surface.handle_tools_call(
        "lead", AgentRole.LEAD, "user_task.finish", {"user_task_id": user_task_id, "outcome": "done"}, 12
    )
    assert finished.ok
    again = await surface.handle_tools_call(
        "lead", AgentRole.LEAD, "user_task.finish", {"user_task_id": user_task_id, "outcome": "done"}, 13
    )
    assert again.ok


async def test_task_wait_timeout_and_cancel_notification(scheduler_stack, audit_log) -> None:
    ledger, registry, scheduler, fake_acp, _woken = scheduler_stack
    surface = McpToolSurface(ledger, registry, scheduler, fake_acp, audit_log)
    user_task = ledger.open_user_task("x", RequestMeta(trace_id="t", actor="lead"))
    task = ledger.create_task(
        user_task.user_task_id,
        __import__("agent_hub.domain", fromlist=["TaskSpec"]).TaskSpec(
            goal="g",
            acceptance="a",
            deadline="2099-01-01T00:00:00.000Z",
            worker="worker-profile",
        ),
        RequestMeta(trace_id="t", actor="lead"),
    )
    waiting = asyncio.create_task(
        surface.handle_tools_call("lead", AgentRole.LEAD, "task.wait", {"task_id": task.task_id, "timeout_s": 5}, 1)
    )
    await _wait_until(lambda: task.task_id in surface._waits)  # 访问内部等待表以构造取消竞态
    surface.handle_cancel(1)
    result = await waiting
    assert result.ok and result.data.timed_out is True


async def test_ask_tools(scheduler_stack, audit_log) -> None:
    ledger, registry, scheduler, fake_acp, _woken = scheduler_stack
    surface = McpToolSurface(ledger, registry, scheduler, fake_acp, audit_log)
    question = PendingQuestion(
        kind=QuestionKind.PERMISSION,
        permission=PermissionAsk(
            question_id="q-1",
            task_id=1,
            agent_id="w-1",
            tool="bash",
            options=(PermissionDecision.ALLOW_ONCE, PermissionDecision.REJECT),
            expires_at="2099-01-01T00:00:00.000Z",
        ),
        remaining_s=10,
    )
    fake_acp.pending_page = PendingPage(questions=(question,))
    pending = await surface.handle_tools_call("lead", AgentRole.LEAD, "ask.pending", {"task_id": 1}, 1)
    assert pending.ok and pending.data.questions == (question,)
    answer = await surface.handle_tools_call(
        "lead",
        AgentRole.LEAD,
        "ask.answer",
        {
            "question_id": "q-1",
            "decision": "allow_once",
            "text": "可以",
            "source": "lead",
        },
        2,
    )
    assert answer.ok
    assert fake_acp.resolves and fake_acp.resolves[0][0] == "q-1"
    fake_acp.resolve_ack = Ack(ok=False, error=None)
    # 工具面不伪造成功：ack 失败且无 error 时仍返回失败 envelope 的 ok=false。
    failed = await surface.handle_tools_call(
        "lead",
        AgentRole.LEAD,
        "ask.answer",
        {"question_id": "q-2", "decision": "reject", "text": "", "source": "user"},
        3,
    )
    assert failed.ok is False
