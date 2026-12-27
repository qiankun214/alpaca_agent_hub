"""ACP 客户端协议与权限测试（使用进程内假宿主）。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from agent_hub.acp.client import AcpCallbacks, AcpClient, AcpConfig
from agent_hub.acp.permissions import PermissionConfig
from agent_hub.audit import AuditConfig, AuditLog
from agent_hub.domain import (
    DecisionSource,
    ErrorCode,
    LeadNotice,
    LeadTriggerKind,
    PermissionDecision,
    RequestMeta,
    RoundOutcome,
    StopReason,
    TaskState,
)
from agent_hub.errors import AcpError


class FakeHost:
    def __init__(self, lead_agent_id: str = "lead-main") -> None:
        self.lead_agent_id = lead_agent_id
        self.incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.opened = False
        self.closed = False
        self.session_seq = 0
        self.close_supported = True

    async def open(self) -> None:
        self.opened = True

    async def close(self) -> None:
        self.closed = True

    async def receive(self) -> dict[str, Any] | None:
        return await self.incoming.get()

    def emit(self, frame: dict[str, Any]) -> None:
        self.incoming.put_nowait(frame)

    async def send(self, frame: dict[str, Any]) -> None:
        self.sent.append(frame)
        method = frame.get("method")
        request_id = frame.get("id")
        if method == "initialize":
            self.emit(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "protocolVersion": 1,
                        "agentCapabilities": {
                            "sessionCapabilities": {"close": {}} if self.close_supported else {},
                            "_meta": {"permission_requests": True, "elicitation": True},
                        },
                    },
                }
            )
        elif method == "host/binding":
            self.emit(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "lead_session": {
                            "session_id": "lead-session",
                            "agent_id": self.lead_agent_id,
                            "capabilities": ["lead"],
                        },
                        "worker_profiles": [
                            {
                                "name": "worker-profile",
                                "capabilities": ["python"],
                                "tools": ["bash"],
                                "permissions": ["read"],
                            }
                        ],
                    },
                }
            )
        elif method == "session/new":
            self.session_seq += 1
            self.emit(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"sessionId": f"worker-session-{self.session_seq}"},
                }
            )
        elif method == "session/close":
            self.emit({"jsonrpc": "2.0", "id": request_id, "result": {}})
        # session/prompt 的最终响应由测试显式 emit。


async def _wait_until(predicate, limit_s: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + limit_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("条件等待超时")


def _meta(actor: str = "lead") -> RequestMeta:
    return RequestMeta(trace_id=f"trace-{actor}", actor=actor)


@pytest.fixture
async def acp_stack(tmp_path):
    audit = AuditLog(AuditConfig(dir=str(tmp_path / "audit")))
    audit.open()
    host = FakeHost()
    callbacks = CallbacksRecorder()
    client = AcpClient(
        AcpConfig(mcp_socket=str(tmp_path / "mcp.sock"), lead_agent_id="lead-main"),
        PermissionConfig(allow_rules=("tool:bash",), timeout_s=5),
        host,
        audit,
        callbacks.as_callbacks(),
    )
    await client.start()
    yield client, host, callbacks, audit
    await client.stop()
    audit.close()


class CallbacksRecorder:
    def __init__(self) -> None:
        self.rounds: list[RoundOutcome] = []
        self.closed_sessions: list[tuple[str, str, str]] = []
        self.questions: list[tuple[Any, int, str, str, str]] = []
        self.timeouts: list[str] = []

    def as_callbacks(self) -> AcpCallbacks:
        return AcpCallbacks(
            on_round_finished=lambda task_id, outcome: self.rounds.append(outcome),
            on_session_closed=lambda agent_id, session_id, reason: self.closed_sessions.append(
                (agent_id, session_id, reason)
            ),
            track_question=lambda ask, task_id, agent_id, session_id, trace_id: self.questions.append(
                (ask, task_id, agent_id, session_id, trace_id)
            ),
            on_permission_timeout=lambda question_id: self.timeouts.append(question_id),
        )


async def test_start_profiles_new_session_and_prompt_round(acp_stack) -> None:
    client, host, callbacks, _audit = acp_stack
    assert host.opened
    assert [item.name for item in client.worker_profiles()] == ["worker-profile"]

    handle = await client.new_worker_session("worker-A", "worker-profile", _meta("hub"))
    assert handle.session_id == "worker-session-1"
    new_frame = next(frame for frame in host.sent if frame.get("method") == "session/new")
    params = new_frame["params"]
    assert params["profile"] == "worker-profile"
    assert params["agent_id"] == "worker-A"
    assert "cwd" not in params and "command" not in params and "env" not in params
    assert params["mcpServers"][0]["role"] == "worker"

    ticket = await client.prompt(handle.session_id, "任务正文", _meta("hub"), task_id=1, timeout_s=60)
    assert ticket.task_id == 1 and ticket.session_id == handle.session_id
    with pytest.raises(AcpError) as exc:
        await client.prompt(handle.session_id, "第二个", _meta("hub"), task_id=1)
    assert exc.value.code is ErrorCode.CONFLICT
    prompt_frame = next(frame for frame in host.sent if frame.get("method") == "session/prompt")
    host.emit(
        {
            "jsonrpc": "2.0",
            "id": prompt_frame["id"],
            "result": {"stopReason": "end_turn"},
        }
    )
    await _wait_until(lambda: len(callbacks.rounds) == 1)
    outcome = callbacks.rounds[0]
    assert outcome.task_id == 1
    assert outcome.stop_reason is StopReason.END_TURN
    assert outcome.round_id == ticket.round_id


async def test_cancel_waits_for_round_finish(acp_stack) -> None:
    client, host, callbacks, _audit = acp_stack
    handle = await client.new_worker_session("worker-A", "worker-profile", _meta("hub"))
    await client.prompt(handle.session_id, "任务", _meta("hub"), task_id=1)
    prompt_frame = next(frame for frame in host.sent if frame.get("method") == "session/prompt")
    cancel_task = asyncio.create_task(client.cancel(handle.session_id, "取消", _meta("hub")))
    await asyncio.sleep(0.02)
    host.emit(
        {
            "jsonrpc": "2.0",
            "id": prompt_frame["id"],
            "result": {"stopReason": "cancelled"},
        }
    )
    ack = await cancel_task
    assert ack.ok
    assert any(frame.get("method") == "session/cancel" for frame in host.sent)
    await _wait_until(lambda: len(callbacks.rounds) == 1)
    assert callbacks.rounds[0].stop_reason is StopReason.CANCELLED


async def test_permission_rule_allow(acp_stack) -> None:
    client, host, callbacks, _audit = acp_stack
    handle = await client.new_worker_session("worker-A", "worker-profile", _meta("hub"))
    await client.prompt(handle.session_id, "任务", _meta("hub"), task_id=1)
    host.emit(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "session/request_permission",
            "params": {
                "sessionId": handle.session_id,
                "toolCall": {
                    "toolCallId": "call-1",
                    "name": "bash",
                    "title": "run",
                    "rawInput": {"command": "ls"},
                },
                "options": [
                    {"optionId": "allow", "name": "allow", "kind": "allow_once"},
                    {"optionId": "reject", "name": "reject", "kind": "reject_once"},
                ],
            },
        }
    )
    await _wait_until(lambda: any(frame.get("id") == 99 for frame in host.sent))
    response = next(frame for frame in host.sent if frame.get("id") == 99)
    assert response["result"]["outcome"]["optionId"] == "allow"
    assert client.pending().questions == ()
    assert callbacks.questions == []


async def test_permission_escalation_and_resolve(acp_stack, tmp_path) -> None:
    _client, _host, _callbacks, audit = acp_stack
    # 用不含放行规则的客户端验证升级路径。
    escalated_host = FakeHost()
    escalated_callbacks = CallbacksRecorder()
    escalated = AcpClient(
        AcpConfig(mcp_socket=str(tmp_path / "mcp2.sock"), lead_agent_id="lead-main"),
        PermissionConfig(timeout_s=5),
        escalated_host,
        audit,
        escalated_callbacks.as_callbacks(),
    )
    await escalated.start()
    try:
        handle = await escalated.new_worker_session("worker-A", "worker-profile", _meta("hub"))
        await escalated.prompt(handle.session_id, "任务", _meta("hub"), task_id=1)
        escalated_host.emit(
            {
                "jsonrpc": "2.0",
                "id": 55,
                "method": "session/request_permission",
                "params": {
                    "sessionId": handle.session_id,
                    "toolCall": {
                        "toolCallId": "c1",
                        "name": "bash",
                        "title": "run",
                        "rawInput": {"command": "ls"},
                    },
                    "options": [
                        {"optionId": "allow", "name": "allow", "kind": "allow_once"},
                        {"optionId": "reject", "name": "reject", "kind": "reject_once"},
                    ],
                },
            }
        )
        await _wait_until(lambda: len(escalated_callbacks.questions) == 1)
        page = escalated.pending()
        assert len(page.questions) == 1
        question = page.questions[0]
        assert question.permission is not None
        ack = await escalated.resolve(
            question.permission.question_id,
            PermissionDecision.ALLOW_ONCE,
            "lead 判断可以",
            DecisionSource.LEAD,
            _meta("lead"),
        )
        assert ack.ok
        assert any(frame.get("id") == 55 for frame in escalated_host.sent)
        response = next(frame for frame in escalated_host.sent if frame.get("id") == 55)
        assert response["result"]["outcome"]["optionId"] == "allow"
        assert escalated.pending().questions == ()
    finally:
        await escalated.stop()


async def test_notify_lead_delivery_and_conflict(acp_stack) -> None:
    client, host, _callbacks, _audit = acp_stack
    notice = LeadNotice(
        user_task_id=1,
        task_id=2,
        kind=LeadTriggerKind.TASK_DONE,
        task_state=TaskState.DONE,
        request="完整用户任务",
        at="2026-12-27T10:00:00.000Z",
    )
    delivery = await client.notify_lead(notice, _meta("scheduler"))
    assert delivery.status == "delivered"
    second = await client.notify_lead(notice, _meta("scheduler"))
    assert second.status == "conflict"
    lead_frame = next(frame for frame in host.sent if frame.get("method") == "session/prompt")
    assert "完整用户任务" in lead_frame["params"]["prompt"][0]["text"]
    host.emit({"jsonrpc": "2.0", "id": lead_frame["id"], "result": {"stopReason": "end_turn"}})
    await asyncio.sleep(0.02)
    third = await client.notify_lead(notice, _meta("scheduler"))
    assert third.status == "delivered"


async def test_host_reports_session_closed(acp_stack) -> None:
    client, host, callbacks, _audit = acp_stack
    handle = await client.new_worker_session("worker-A", "worker-profile", _meta("hub"))
    host.emit(
        {
            "jsonrpc": "2.0",
            "method": "session/closed",
            "params": {"sessionId": handle.session_id, "reason": "host_lost"},
        }
    )
    await _wait_until(lambda: len(callbacks.closed_sessions) == 1)
    assert callbacks.closed_sessions[0] == ("worker-A", "worker-session-1", "host_lost")
