"""MCP 工具面：11 个工具的参数校验、权限、幂等与 task.wait 等待表。"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from agent_hub.audit import AuditLog
from agent_hub.domain import (
    TERMINAL_TASK_STATES,
    AgentPage,
    AgentQuery,
    AgentRole,
    AuditRecord,
    DecisionAnswer,
    DecisionSource,
    ErrorCode,
    ErrorEnvelope,
    PermissionDecision,
    QuestionAnswer,
    RequestMeta,
    Task,
    TaskFilter,
    TaskListPage,
    TaskReceipt,
    TaskResult,
    TaskSpec,
    TaskState,
    TaskView,
    TaskWaitResult,
    UserTaskReceipt,
    UserTaskState,
    WorkerProfile,
    utc_now_ts,
)
from agent_hub.errors import AuditError, HubError
from agent_hub.hub.ledger import TaskLedger
from agent_hub.hub.registry import Registry
from agent_hub.hub.scheduler import Scheduler
from agent_hub.observability import get_logger
from agent_hub.serde import canonical_json, sha256_text, to_jsonable, utf8_size

_LOG = get_logger("mcp")

C5_TOOLS: frozenset[str] = frozenset(
    {"user_task.open", "task.assign", "task.complete", "user_task.finish", "ask.answer"}
)

TOOL_NAMES: tuple[str, ...] = (
    "agent.list",
    "user_task.open",
    "task.assign",
    "task.status",
    "task.list",
    "task.complete",
    "task.cancel",
    "task.wait",
    "user_task.finish",
    "ask.pending",
    "ask.answer",
)

_ROLE_MATRIX: dict[str, tuple[AgentRole, ...]] = {
    "agent.list": (AgentRole.LEAD, AgentRole.WORKER),
    "user_task.open": (AgentRole.LEAD,),
    "task.assign": (AgentRole.LEAD,),
    "task.status": (AgentRole.LEAD, AgentRole.WORKER),
    "task.list": (AgentRole.LEAD,),
    "task.complete": (AgentRole.WORKER,),
    "task.cancel": (AgentRole.LEAD,),
    "task.wait": (AgentRole.LEAD,),
    "user_task.finish": (AgentRole.LEAD,),
    "ask.pending": (AgentRole.LEAD,),
    "ask.answer": (AgentRole.LEAD,),
}

_IDEMPOTENCY_TTL_S = 24 * 3600


@dataclass(frozen=True, slots=True)
class ToolContext:
    """一次 tools/call 的调用上下文，身份来自连接绑定。"""

    agent_id: str
    role: AgentRole
    trace_id: str
    client_request_id: str | None
    request_id: int | str
    received_at: str


@dataclass(frozen=True, slots=True)
class ToolResultEnvelope:
    """所有工具的统一返回。"""

    ok: bool
    data: Any = None
    error: ErrorEnvelope | None = None


@dataclass(slots=True)
class IdempotencyEntry:
    actor: str
    client_request_id: str
    tool: str
    args_fingerprint: str
    result: ToolResultEnvelope
    created_at_monotonic: float
    expires_at_monotonic: float


@dataclass(slots=True)
class TaskWaitEntry:
    task_id: int
    request_id: int | str
    actor: str
    trace_id: str
    future: asyncio.Future[TaskWaitResult]
    deadline_monotonic: float


@dataclass(slots=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, object]
    roles: tuple[AgentRole, ...] = field(default_factory=tuple)


def _schema(properties: dict[str, object], required: list[str]) -> dict[str, object]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": True,
    }


_STRING = {"type": "string"}
_INT = {"type": "integer"}
_BOOL = {"type": "boolean"}
_QUESTION_ANSWER = {
    "type": "object",
    "properties": {
        "id": _STRING,
        "selected": {"type": "array", "items": _STRING},
        "custom": {"type": ["string", "null"]},
    },
    "required": ["id"],
    "additionalProperties": True,
}

TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        "agent.list",
        "查看在册 worker（含 runtime、workspace 与休眠状态）及 hub 配置的 worker profile。",
        _schema({"capability": {"type": ["string", "null"]}}, []),
        (AgentRole.LEAD, AgentRole.WORKER),
    ),
    ToolSpec(
        "user_task.open",
        "保存一次完整用户任务，返回 user_task_id；不触发 lead。",
        _schema({"request": _STRING}, ["request"]),
        (AgentRole.LEAD,),
    ),
    ToolSpec(
        "task.assign",
        "在指定用户任务下点名 worker session 或 worker profile，带 workspace 建子任务并入队。",
        _schema(
            {
                "user_task_id": _INT,
                "goal": _STRING,
                "acceptance": _STRING,
                "deadline": _STRING,
                "workspace": _STRING,
                "worker": _STRING,
                "capabilities": {"type": "array", "items": _STRING},
            },
            ["user_task_id", "goal", "acceptance", "deadline", "workspace", "worker"],
        ),
        (AgentRole.LEAD,),
    ),
    ToolSpec(
        "task.status",
        "查询任务当前状态、占用者、workspace 与最近状态变化。",
        _schema({"task_id": _INT}, ["task_id"]),
        (AgentRole.LEAD, AgentRole.WORKER),
    ),
    ToolSpec(
        "task.list",
        "按状态、worker、用户任务盘点任务。",
        _schema(
            {
                "state": {"type": ["string", "null"]},
                "worker": {"type": ["string", "null"]},
                "user_task_id": {"type": ["integer", "null"]},
                "limit": _INT,
                "cursor": {"type": ["string", "null"]},
            },
            [],
        ),
        (AgentRole.LEAD,),
    ),
    ToolSpec(
        "task.complete",
        "worker 交付任务结果并释放占用，任务进入 done。",
        _schema(
            {
                "task_id": _INT,
                "summary": _STRING,
                "refs": {"type": "array", "items": _STRING},
                "usage": {"type": ["object", "null"]},
            },
            ["task_id", "summary"],
        ),
        (AgentRole.WORKER,),
    ),
    ToolSpec(
        "task.cancel",
        "lead 撤回任务，结束 worker runtime 并保留会话，释放占用。",
        _schema({"task_id": _INT, "reason": _STRING}, ["task_id", "reason"]),
        (AgentRole.LEAD,),
    ),
    ToolSpec(
        "task.wait",
        "在同一 turn 内等待任务终态，或读取终态结果；最多 60 秒。",
        _schema({"task_id": _INT, "timeout_s": _INT}, ["task_id"]),
        (AgentRole.LEAD,),
    ),
    ToolSpec(
        "user_task.finish",
        "以 done 或 cancelled 结束用户任务。",
        _schema({"user_task_id": _INT, "outcome": _STRING}, ["user_task_id", "outcome"]),
        (AgentRole.LEAD,),
    ),
    ToolSpec(
        "ask.pending",
        "查看等待回答的权限请求与原生提问。",
        _schema({"task_id": {"type": ["integer", "null"]}}, []),
        (AgentRole.LEAD,),
    ),
    ToolSpec(
        "ask.answer",
        "回答一条待决策并写回发起请求的 worker。",
        _schema(
            {
                "question_id": _STRING,
                "decision": {"type": ["string", "null"]},
                "answers": {"type": "array", "items": _QUESTION_ANSWER},
                "text": _STRING,
                "source": _STRING,
            },
            ["question_id", "source"],
        ),
        (AgentRole.LEAD,),
    ),
)


class _ToolFailure(HubError):
    """内部使用的工具错误，转换为业务错误 envelope。"""


def _ok(data: Any = None) -> ToolResultEnvelope:
    return ToolResultEnvelope(ok=True, data=data)


def _err(code: ErrorCode, message: str, details: dict[str, str] | None = None) -> ToolResultEnvelope:
    return ToolResultEnvelope(ok=False, error=ErrorEnvelope(code, message, details))


class McpToolSurface:
    """MCP 工具面组件。"""

    def __init__(
        self,
        ledger: TaskLedger,
        registry: Registry,
        scheduler: Scheduler,
        worker_adapter: Any,
        audit: AuditLog,
        *,
        profiles_provider: Callable[[], tuple[WorkerProfile, ...]] | None = None,
        allowed_workspace_roots: tuple[str, ...] = (),
    ) -> None:
        # worker_adapter 以 duck typing 注入，只使用 pending / resolve，避免依赖 runtime 实现。
        self._ledger = ledger
        self._registry = registry
        self._scheduler = scheduler
        self._worker_adapter = worker_adapter
        self._audit = audit
        self._profiles_provider = profiles_provider
        self._allowed_workspace_roots = tuple(os.path.realpath(root) for root in allowed_workspace_roots)
        self._idempotency: dict[tuple[str, str], IdempotencyEntry] = {}
        self._waits: dict[int, TaskWaitEntry] = {}
        self._closing = False
        self._handlers: dict[str, Any] = {
            "agent.list": self._tool_agent_list,
            "user_task.open": self._tool_user_task_open,
            "task.assign": self._tool_task_assign,
            "task.status": self._tool_task_status,
            "task.list": self._tool_task_list,
            "task.complete": self._tool_task_complete,
            "task.cancel": self._tool_task_cancel,
            "task.wait": self._tool_task_wait,
            "user_task.finish": self._tool_user_task_finish,
            "ask.pending": self._tool_ask_pending,
            "ask.answer": self._tool_ask_answer,
        }

    def set_closing(self, closing: bool = True) -> None:
        """标记工具面正在关闭；之后的新调用快速返回 unavailable。"""
        self._closing = closing

    # ------------------------------------------------------------------
    # 协议入口
    # ------------------------------------------------------------------
    def handle_initialize(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """MCP initialize 握手。"""
        requested = (params or {}).get("protocolVersion")
        version = requested if isinstance(requested, str) and requested else "2025-06-18"
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "alpaca_agent_hub", "version": "0.1.0"},
        }

    # 组件设计中的函数名别名，便于按设计文档调用。
    def initialize_handler(self, request: dict[str, Any] | None = None) -> dict[str, Any]:
        """兼容设计文档中的 initialize_handler 名称。"""
        if isinstance(request, dict) and isinstance(request.get("params"), dict):
            return self.handle_initialize(request["params"])
        return self.handle_initialize(request)

    def tools_list(self) -> list[dict[str, Any]]:
        """返回本期 11 个工具与 schema。"""
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "inputSchema": spec.input_schema,
            }
            for spec in TOOL_SPECS
        ]

    def list_tools(self) -> list[dict[str, Any]]:
        """兼容设计文档中的 list_tools 名称。"""
        return self.tools_list()

    async def handle_frame(self, actor: str, role: AgentRole, frame: dict[str, Any]) -> dict[str, Any] | None:
        """处理一条已绑定连接的 MCP 帧；通知返回 None。"""
        if not isinstance(role, AgentRole):
            try:
                role = AgentRole(role)
            except ValueError:
                return self._rpc_error(frame.get("id"), -32602, "invalid role")
        method = frame.get("method")
        request_id = frame.get("id")
        if not isinstance(frame.get("jsonrpc"), str) or frame.get("jsonrpc") != "2.0":
            return self._rpc_error(request_id, -32600, "invalid jsonrpc")
        if not isinstance(method, str) or not method:
            return self._rpc_error(request_id, -32602, "invalid method")
        params = frame.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return self._rpc_error(request_id, -32602, "params must be an object")
        if method == "initialize":
            if request_id is None:
                return None
            return {"jsonrpc": "2.0", "id": request_id, "result": self.handle_initialize(params)}
        if method == "tools/list":
            if request_id is None:
                return None
            self._audit_tools_list(actor, role, len(TOOL_SPECS))
            return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": self.tools_list()}}
        if method == "notifications/cancelled":
            request = params.get("requestId")
            self.handle_cancel(request)
            return None
        if method == "tools/call":
            if request_id is None:
                return None
            name = params.get("name")
            arguments = params.get("arguments")
            if not isinstance(name, str) or not name or not isinstance(arguments, dict):
                return self._rpc_error(request_id, -32602, "tools/call 需要 name 与 arguments")
            if name not in self._handlers:
                return self._rpc_error(request_id, -32601, f"unknown tool: {name}")
            meta_extra = params.get("_meta")
            if not isinstance(meta_extra, dict):
                meta_extra = {}
            trace_id = _pick_meta(params, meta_extra, arguments, "trace_id")
            client_request_id = _pick_meta(params, meta_extra, arguments, "client_request_id")
            envelope = await self.handle_tools_call(
                actor,
                role,
                name,
                arguments,
                request_id,
                trace_id=trace_id,
                client_request_id=client_request_id,
            )
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": canonical_json(envelope),
                        }
                    ],
                    "structuredContent": to_jsonable(envelope),
                    "isError": not envelope.ok,
                },
            }
        return self._rpc_error(request_id, -32601, f"method not found: {method}")

    async def receive_call(self, connection: Any, request: dict[str, Any]) -> dict[str, Any] | None:
        """兼容设计文档中的 receive_call：从连接读取已绑定身份并路由一帧。"""
        actor = getattr(connection, "agent_id", None) or getattr(connection, "actor", None)
        role = getattr(connection, "role", None)
        if isinstance(role, str):
            role = AgentRole(role)
        if not isinstance(actor, str) or not isinstance(role, AgentRole):
            raise _ToolFailure("连接缺少已绑定身份", code=ErrorCode.INTERNAL)
        return await self.handle_frame(actor, role, request)

    @staticmethod
    def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any] | None:
        if request_id is None:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    # ------------------------------------------------------------------
    # 工具调用公共流水线
    # ------------------------------------------------------------------
    async def handle_tools_call(
        self,
        actor: str,
        role: AgentRole,
        tool: str,
        arguments: dict[str, Any],
        request_id: int | str,
        *,
        trace_id: str | None = None,
        client_request_id: str | None = None,
    ) -> ToolResultEnvelope:
        """执行一次 tools/call 的公共流水线。"""
        started = time.perf_counter()
        if not isinstance(role, AgentRole):
            try:
                role = AgentRole(role)
            except ValueError:
                return _err(ErrorCode.DENIED, "角色非法")
        resolved_trace = trace_id or f"trace-{uuid.uuid4().hex[:16]}"
        ctx = ToolContext(
            agent_id=actor,
            role=role,
            trace_id=resolved_trace,
            client_request_id=client_request_id,
            request_id=request_id,
            received_at=utc_now_ts(),
        )
        normalized: dict[str, Any] = {}
        result: ToolResultEnvelope
        if self._closing:
            result = _err(ErrorCode.UNAVAILABLE, "hub 正在关闭")
            self._audit_tool_call(ctx, tool, arguments, result, started, {})
            return result
        try:
            if tool not in self._handlers:
                return _err(ErrorCode.NOT_FOUND, f"未知工具：{tool}")
            if role not in _ROLE_MATRIX[tool]:
                raise _ToolFailure(f"角色 {role.value} 不能调用 {tool}", code=ErrorCode.DENIED)
            normalized = self._validate_args(tool, arguments)
            idem_key = (actor, client_request_id) if client_request_id and tool in C5_TOOLS else None
            if idem_key is not None:
                cached = self._idempotency.get(idem_key)
                if cached is not None and cached.expires_at_monotonic <= time.monotonic():
                    self._idempotency.pop(idem_key, None)
                    cached = None
                if cached is not None:
                    fingerprint = sha256_text(canonical_json(normalized))
                    if cached.tool != tool or cached.args_fingerprint != fingerprint:
                        raise _ToolFailure("同一 client_request_id 的工具或参数不同", code=ErrorCode.CONFLICT)
                    self._audit_tool_call(
                        ctx, tool, arguments, cached.result, started, self._infer_ids(arguments, cached.result)
                    )
                    return cached.result
            handler = self._handlers[tool]
            result = await handler(ctx, normalized)
        except HubError as exc:
            result = ToolResultEnvelope(ok=False, error=exc.envelope)
        except Exception as exc:
            _LOG.exception("工具调用非预期异常：tool=%s", tool)
            result = ToolResultEnvelope(
                ok=False,
                error=ErrorEnvelope(ErrorCode.INTERNAL, f"内部错误：{type(exc).__name__}"),
            )
        if client_request_id and tool in C5_TOOLS:
            fingerprint = sha256_text(canonical_json(normalized))
            now = time.monotonic()
            self._idempotency[(actor, client_request_id)] = IdempotencyEntry(
                actor=actor,
                client_request_id=client_request_id,
                tool=tool,
                args_fingerprint=fingerprint,
                result=result,
                created_at_monotonic=now,
                expires_at_monotonic=now + _IDEMPOTENCY_TTL_S,
            )
        self._audit_tool_call(ctx, tool, arguments, result, started, self._infer_ids(arguments, result))
        return result

    def _audit_tool_call(
        self,
        ctx: ToolContext,
        tool: str,
        arguments: dict[str, Any],
        result: ToolResultEnvelope,
        started: float,
        ids: tuple[int | None, int | None],
    ) -> None:
        task_id, user_task_id = ids
        if result.ok:
            result_text = "ok"
            if tool == "task.wait" and isinstance(result.data, TaskWaitResult) and result.data.timed_out:
                result_text = "timeout"
        elif result.error is not None:
            result_text = "denied" if result.error.code is ErrorCode.DENIED else f"error:{result.error.code.value}"
        else:
            result_text = "error:internal"
        record = AuditRecord(
            ts=ctx.received_at,
            layer="mcp",
            kind="tools/call",
            actor=ctx.agent_id,
            target="hub",
            direction="in",
            result=result_text,
            task_id=task_id,
            user_task_id=user_task_id,
            trace_id=ctx.trace_id,
            method=tool,
            args=arguments,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
        try:
            self._audit.emit(record)
        except AuditError as exc:
            _LOG.warning("工具审计投递失败：tool=%s 错误=%s", tool, exc.code.value)

    def _audit_tools_list(self, actor: str, role: AgentRole, count: int) -> None:
        record = AuditRecord(
            ts=utc_now_ts(),
            layer="mcp",
            kind="tools/list",
            actor=actor,
            target="hub",
            direction="in",
            result="ok",
            trace_id=f"tools-list-{uuid.uuid4().hex[:12]}",
            method="tools/list",
            args={"role": role.value, "tool_count": count},
        )
        try:
            self._audit.emit(record)
        except AuditError as exc:
            _LOG.warning("tools/list 审计投递失败：%s", exc.code.value)

    @staticmethod
    def _infer_ids(args: dict[str, Any], result: ToolResultEnvelope) -> tuple[int | None, int | None]:
        task_id = args.get("task_id") if isinstance(args.get("task_id"), int) else None
        user_task_id = args.get("user_task_id") if isinstance(args.get("user_task_id"), int) else None
        data = result.data
        if isinstance(data, TaskReceipt):
            task_id = data.task_id
        elif isinstance(data, UserTaskReceipt):
            user_task_id = data.user_task_id
        elif isinstance(data, TaskView):
            task_id = data.task.task_id
            user_task_id = data.task.user_task_id
        elif isinstance(data, TaskWaitResult):
            task_id = data.task.task.task_id
            user_task_id = data.task.task.user_task_id
        elif isinstance(data, TaskListPage) and data.tasks:
            pass
        return task_id, user_task_id

    # ------------------------------------------------------------------
    # 参数校验
    # ------------------------------------------------------------------
    def _validate_workspace(self, raw: dict[str, Any]) -> str:
        workspace = _require_str(raw, "workspace")
        if utf8_size(workspace) > 4096:
            raise _ToolFailure("workspace 不超过 4096 B", code=ErrorCode.INVALID_ARGUMENT)
        if not os.path.isabs(workspace):
            raise _ToolFailure("workspace 必须是绝对路径", code=ErrorCode.INVALID_ARGUMENT)
        try:
            exists = os.path.isdir(workspace)
        except (OSError, ValueError):
            exists = False
        if not exists:
            raise _ToolFailure("workspace 不存在或不是目录", code=ErrorCode.INVALID_ARGUMENT)
        resolved = os.path.realpath(workspace)
        for root in self._allowed_workspace_roots:
            try:
                if os.path.commonpath((resolved, root)) == root:
                    return workspace
            except ValueError:
                continue
        raise _ToolFailure("workspace 不在允许根目录内", code=ErrorCode.INVALID_ARGUMENT)

    def _validate_args(self, tool: str, raw: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise _ToolFailure("arguments 必须是对象", code=ErrorCode.INVALID_ARGUMENT)
        if tool == "agent.list":
            capability = raw.get("capability")
            if capability is not None and not isinstance(capability, str):
                raise _ToolFailure("capability 必须是字符串或 null", code=ErrorCode.INVALID_ARGUMENT)
            return {"capability": capability}
        if tool == "user_task.open":
            request = _require_str(raw, "request")
            if not request:
                raise _ToolFailure("request 不能为空", code=ErrorCode.INVALID_ARGUMENT)
            return {"request": request}
        if tool == "task.assign":
            user_task_id = _require_positive_int(raw, "user_task_id")
            goal = _require_str(raw, "goal")
            acceptance = _require_str(raw, "acceptance")
            if not goal or utf8_size(goal) > 8 * 1024:
                raise _ToolFailure("goal 必须非空且不超过 8 KiB", code=ErrorCode.INVALID_ARGUMENT)
            if not acceptance or utf8_size(acceptance) > 2 * 1024:
                raise _ToolFailure("acceptance 必须非空且不超过 2 KiB", code=ErrorCode.INVALID_ARGUMENT)
            deadline = _require_str(raw, "deadline")
            if not _is_ts(deadline) or deadline <= utc_now_ts():
                raise _ToolFailure("deadline 必须是晚于当前时间的 UTC 时间", code=ErrorCode.INVALID_ARGUMENT)
            workspace = self._validate_workspace(raw)
            worker = _require_str(raw, "worker")
            if not worker:
                raise _ToolFailure("worker 不能为空", code=ErrorCode.INVALID_ARGUMENT)
            capabilities = raw.get("capabilities", [])
            if capabilities is None:
                capabilities = []
            if not isinstance(capabilities, list) or any(
                not isinstance(item, str) or not item for item in capabilities
            ):
                raise _ToolFailure("capabilities 必须是字符串数组", code=ErrorCode.INVALID_ARGUMENT)
            return {
                "user_task_id": user_task_id,
                "goal": goal,
                "acceptance": acceptance,
                "deadline": deadline,
                "workspace": workspace,
                "worker": worker,
                "capabilities": tuple(capabilities),
            }
        if tool == "task.status":
            return {"task_id": _require_positive_int(raw, "task_id")}
        if tool == "task.list":
            state_raw = raw.get("state")
            state = None
            if state_raw is not None:
                if not isinstance(state_raw, str):
                    raise _ToolFailure("state 非法", code=ErrorCode.INVALID_ARGUMENT)
                try:
                    state = TaskState(state_raw)
                except ValueError as exc:
                    raise _ToolFailure("state 非法", code=ErrorCode.INVALID_ARGUMENT) from exc
            worker = raw.get("worker")
            if worker is not None and not isinstance(worker, str):
                raise _ToolFailure("worker 必须是字符串或 null", code=ErrorCode.INVALID_ARGUMENT)
            user_task_id = raw.get("user_task_id")
            if user_task_id is not None:
                user_task_id = _require_positive_int(raw, "user_task_id")
            limit = raw.get("limit", 50)
            if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 200):
                raise _ToolFailure("limit 必须在 1..200", code=ErrorCode.INVALID_ARGUMENT)
            cursor = raw.get("cursor")
            if cursor is not None and not isinstance(cursor, str):
                raise _ToolFailure("cursor 必须是字符串或 null", code=ErrorCode.INVALID_ARGUMENT)
            return {
                "state": state,
                "worker": worker,
                "user_task_id": user_task_id,
                "limit": limit,
                "cursor": cursor,
            }
        if tool == "task.complete":
            task_id = _require_positive_int(raw, "task_id")
            summary = _require_str(raw, "summary")
            if not summary or utf8_size(summary) > 16 * 1024:
                raise _ToolFailure("summary 必须非空且不超过 16 KiB", code=ErrorCode.INVALID_ARGUMENT)
            refs_raw = raw.get("refs", [])
            if refs_raw is None:
                refs_raw = []
            if not isinstance(refs_raw, list) or len(refs_raw) > 32:
                raise _ToolFailure("refs 最多 32 项", code=ErrorCode.INVALID_ARGUMENT)
            for ref in refs_raw:
                if not isinstance(ref, str) or utf8_size(ref) > 256:
                    raise _ToolFailure("ref 非法或超过 256 B", code=ErrorCode.INVALID_ARGUMENT)
            usage_raw = raw.get("usage")
            usage: dict[str, int] | None = None
            if usage_raw is not None:
                if not isinstance(usage_raw, dict):
                    raise _ToolFailure("usage 必须是对象或 null", code=ErrorCode.INVALID_ARGUMENT)
                usage = {}
                for key, value in usage_raw.items():
                    if not isinstance(key, str) or isinstance(value, bool) or not isinstance(value, int) or value < 0:
                        raise _ToolFailure("usage 键值非法", code=ErrorCode.INVALID_ARGUMENT)
                    usage[key] = value
            return {
                "task_id": task_id,
                "summary": summary,
                "refs": tuple(refs_raw),
                "usage": usage,
            }
        if tool == "task.cancel":
            task_id = _require_positive_int(raw, "task_id")
            reason = _require_str(raw, "reason")
            if not reason or utf8_size(reason) > 512:
                raise _ToolFailure("reason 必须非空且不超过 512 B", code=ErrorCode.INVALID_ARGUMENT)
            return {"task_id": task_id, "reason": reason}
        if tool == "task.wait":
            task_id = _require_positive_int(raw, "task_id")
            timeout = raw.get("timeout_s", 30)
            if isinstance(timeout, bool) or not isinstance(timeout, int):
                raise _ToolFailure("timeout_s 必须是整数", code=ErrorCode.INVALID_ARGUMENT)
            timeout = max(1, min(60, timeout))
            return {"task_id": task_id, "timeout_s": timeout}
        if tool == "user_task.finish":
            user_task_id = _require_positive_int(raw, "user_task_id")
            outcome_raw = _require_str(raw, "outcome")
            if outcome_raw not in {UserTaskState.DONE.value, UserTaskState.CANCELLED.value}:
                raise _ToolFailure("outcome 只能是 done 或 cancelled", code=ErrorCode.INVALID_ARGUMENT)
            return {"user_task_id": user_task_id, "outcome": UserTaskState(outcome_raw)}
        if tool == "ask.pending":
            task_id = raw.get("task_id")
            if task_id is not None:
                task_id = _require_positive_int(raw, "task_id")
            return {"task_id": task_id}
        if tool == "ask.answer":
            question_id = _require_str(raw, "question_id")
            source_raw = _require_str(raw, "source")
            if source_raw not in {DecisionSource.LEAD.value, DecisionSource.USER.value}:
                raise _ToolFailure("source 只接受 lead 或 user", code=ErrorCode.INVALID_ARGUMENT)
            decision_raw = raw.get("decision")
            decision: PermissionDecision | None = None
            if decision_raw is not None:
                if not isinstance(decision_raw, str):
                    raise _ToolFailure("decision 必须是字符串或 null", code=ErrorCode.INVALID_ARGUMENT)
                try:
                    decision = PermissionDecision(decision_raw)
                except ValueError as exc:
                    raise _ToolFailure("decision 非法", code=ErrorCode.INVALID_ARGUMENT) from exc
            answers_raw = raw.get("answers", [])
            if answers_raw is None:
                answers_raw = []
            if not isinstance(answers_raw, list):
                raise _ToolFailure("answers 必须是对象数组", code=ErrorCode.INVALID_ARGUMENT)
            answers: list[QuestionAnswer] = []
            for item in answers_raw:
                if not isinstance(item, dict):
                    raise _ToolFailure("answers 每项必须是对象", code=ErrorCode.INVALID_ARGUMENT)
                answer_id = _require_str(item, "id")
                selected_raw = item.get("selected", [])
                if selected_raw is None:
                    selected_raw = []
                if not isinstance(selected_raw, list) or any(not isinstance(label, str) for label in selected_raw):
                    raise _ToolFailure("answers.selected 必须是字符串数组", code=ErrorCode.INVALID_ARGUMENT)
                custom_raw = item.get("custom")
                if custom_raw is not None:
                    if not isinstance(custom_raw, str):
                        raise _ToolFailure("answers.custom 必须是字符串或 null", code=ErrorCode.INVALID_ARGUMENT)
                    if utf8_size(custom_raw) > 2 * 1024:
                        raise _ToolFailure("answers.custom 不超过 2 KiB", code=ErrorCode.INVALID_ARGUMENT)
                answers.append(QuestionAnswer(id=answer_id, selected=tuple(selected_raw), custom=custom_raw))
            if decision is not None and answers:
                raise _ToolFailure("decision 与 answers 不能同时填写", code=ErrorCode.INVALID_ARGUMENT)
            text = raw.get("text", "")
            if not isinstance(text, str):
                raise _ToolFailure("text 必须是字符串", code=ErrorCode.INVALID_ARGUMENT)
            if utf8_size(text) > 4096:
                raise _ToolFailure("text 不超过 4 KiB", code=ErrorCode.INVALID_ARGUMENT)
            return {
                "question_id": question_id,
                "decision": decision,
                "answers": tuple(answers),
                "text": text,
                "source": DecisionSource(source_raw),
            }
        raise _ToolFailure(f"未知工具：{tool}", code=ErrorCode.NOT_FOUND)

    @staticmethod
    def _meta(ctx: ToolContext, client_request_id: str | None = None) -> RequestMeta:
        return RequestMeta(
            trace_id=ctx.trace_id,
            actor=ctx.agent_id,
            client_request_id=client_request_id if client_request_id is not None else ctx.client_request_id,
        )

    # ------------------------------------------------------------------
    # 11 个工具处理器
    # ------------------------------------------------------------------
    async def _tool_agent_list(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResultEnvelope:
        query = AgentQuery(capability=args.get("capability"))
        page = self._registry.page(query)
        if self._profiles_provider is None:
            profiles: tuple[WorkerProfile, ...] = ()
        else:
            try:
                profiles = tuple(self._profiles_provider())
            except HubError as exc:
                return ToolResultEnvelope(ok=False, error=exc.envelope)
            except Exception:
                _LOG.exception("读取 worker profile 目录失败")
                return _err(ErrorCode.UNAVAILABLE, "worker profile 目录不可用")
        return _ok(AgentPage(agents=page.agents, profiles=profiles))

    async def _tool_user_task_open(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResultEnvelope:
        task = self._ledger.open_user_task(args["request"], self._meta(ctx))
        return _ok(UserTaskReceipt(user_task_id=task.user_task_id, state=task.state))

    async def _tool_task_assign(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResultEnvelope:
        user_task = self._ledger.user_task(args["user_task_id"])
        if user_task is None:
            return _err(ErrorCode.NOT_FOUND, "用户任务不存在")
        if user_task.state is not UserTaskState.OPEN:
            return _err(ErrorCode.CONFLICT, "用户任务已结束")
        spec = TaskSpec(
            goal=args["goal"],
            acceptance=args["acceptance"],
            deadline=args["deadline"],
            workspace=args["workspace"],
            worker=args["worker"],
            capabilities=tuple(args.get("capabilities") or ()),
        )
        meta = self._meta(ctx)
        task = self._ledger.create_task(args["user_task_id"], spec, meta)
        receipt = await self._scheduler.submit(task, meta)
        return _ok(receipt)

    async def _tool_task_status(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResultEnvelope:
        task = self._ledger.task(args["task_id"])
        if task is None:
            return _err(ErrorCode.NOT_FOUND, "任务不存在")
        if ctx.role is AgentRole.WORKER and task.assignee != ctx.agent_id:
            return _err(ErrorCode.NOT_FOUND, "任务不存在或不属于当前 worker")
        events = self._ledger.events(task.task_id)
        return _ok(TaskView(task=task, last_events=events[-20:]))

    async def _tool_task_list(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResultEnvelope:
        filter_value = TaskFilter(
            state=args.get("state"),
            worker=args.get("worker"),
            user_task_id=args.get("user_task_id"),
            limit=args.get("limit", 50),
            cursor=args.get("cursor"),
        )
        return _ok(self._ledger.page(filter_value))

    async def _tool_task_complete(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResultEnvelope:
        task = self._ledger.task(args["task_id"])
        if task is None:
            return _err(ErrorCode.NOT_FOUND, "任务不存在")
        if task.assignee != ctx.agent_id:
            return _err(ErrorCode.CONFLICT, "任务当前不由该 worker 持有")
        if task.state is TaskState.DONE:
            return _ok()
        if task.state is not TaskState.RUNNING:
            return _err(ErrorCode.CONFLICT, f"任务当前状态为 {task.state.value}，不能交付结果")
        result = TaskResult(
            task_id=task.task_id,
            summary=args["summary"],
            refs=tuple(args.get("refs") or ()),
            usage=args.get("usage"),
        )
        meta = self._meta(ctx)
        self._ledger.attach_result(result, meta, utc_now_ts())
        self._scheduler.release_agent(ctx.agent_id, meta)
        return _ok()

    async def _tool_task_cancel(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResultEnvelope:
        ack = await self._scheduler.cancel(args["task_id"], args["reason"], self._meta(ctx))
        if ack.ok:
            return _ok()
        return ToolResultEnvelope(ok=False, error=ack.error or ErrorEnvelope(ErrorCode.INTERNAL, "取消失败"))

    async def _tool_task_wait(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResultEnvelope:
        task_id = args["task_id"]
        timeout_s = args["timeout_s"]
        task = self._ledger.task(task_id)
        if task is None:
            return _err(ErrorCode.NOT_FOUND, "任务不存在")
        view = self._task_view(task)
        if task.state in TERMINAL_TASK_STATES:
            result = self._ledger.result(task_id) if task.state is TaskState.DONE else None
            return _ok(TaskWaitResult(task=view, result=result, timed_out=False))
        if self._closing:
            return _err(ErrorCode.UNAVAILABLE, "hub 正在关闭")
        if task_id in self._waits:
            return _err(ErrorCode.CONFLICT, "同一任务已有等待者")
        loop = asyncio.get_running_loop()
        future: asyncio.Future[TaskWaitResult] = loop.create_future()
        entry = TaskWaitEntry(
            task_id=task_id,
            request_id=ctx.request_id,
            actor=ctx.agent_id,
            trace_id=ctx.trace_id,
            future=future,
            deadline_monotonic=time.monotonic() + timeout_s,
        )
        self._waits[task_id] = entry
        # 登记后重读，避免任务在登记前刚好进入终态而漏唤醒。
        latest = self._ledger.task(task_id)
        if latest is None or latest.state in TERMINAL_TASK_STATES:
            self._waits.pop(task_id, None)
            if latest is None:
                return _err(ErrorCode.NOT_FOUND, "任务不存在")
            result = self._ledger.result(task_id) if latest.state is TaskState.DONE else None
            return _ok(TaskWaitResult(task=self._task_view(latest), result=result, timed_out=False))
        try:
            waited = await asyncio.wait_for(asyncio.shield(future), timeout=timeout_s)
        except TimeoutError:
            self._remove_wait(task_id, entry)
            latest = self._ledger.task(task_id)
            if latest is None:
                return _err(ErrorCode.NOT_FOUND, "任务不存在")
            result = self._ledger.result(task_id) if latest.state is TaskState.DONE else None
            return _ok(TaskWaitResult(task=self._task_view(latest), result=result, timed_out=True))
        finally:
            self._remove_wait(task_id, entry)
        return _ok(waited)

    async def _tool_user_task_finish(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResultEnvelope:
        user_task = self._ledger.user_task(args["user_task_id"])
        if user_task is None:
            return _err(ErrorCode.NOT_FOUND, "用户任务不存在")
        outcome: UserTaskState = args["outcome"]
        if user_task.state is outcome:
            return _ok()
        if user_task.state is not UserTaskState.OPEN:
            return _err(ErrorCode.CONFLICT, "用户任务已以另一个终态结束")
        ack = self._ledger.finish_user_task(args["user_task_id"], outcome, self._meta(ctx))
        if ack.ok:
            return _ok()
        return ToolResultEnvelope(ok=False, error=ack.error or ErrorEnvelope(ErrorCode.INTERNAL, "结束用户任务失败"))

    async def _tool_ask_pending(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResultEnvelope:
        return _ok(self._worker_adapter.pending(args.get("task_id")))

    async def _tool_ask_answer(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResultEnvelope:
        answer = DecisionAnswer(
            question_id=args["question_id"],
            source=args["source"],
            decision=args["decision"],
            answers=tuple(args.get("answers") or ()),
            text=args["text"],
        )
        ack = await self._worker_adapter.resolve(answer.question_id, answer, self._meta(ctx))
        if ack.ok:
            return _ok()
        return ToolResultEnvelope(ok=False, error=ack.error or ErrorEnvelope(ErrorCode.INTERNAL, "回答待决策失败"))

    # ------------------------------------------------------------------
    # task.wait 等待表
    # ------------------------------------------------------------------
    def wake_task(self, task_id: int, view: TaskView) -> None:
        """调度核心回调：唤醒匹配的 task.wait 等待者。"""
        entry = self._waits.pop(task_id, None)
        if entry is None or entry.future.done():
            return
        result = None
        if view.task.state is TaskState.DONE:
            result = self._ledger.result(task_id)
        entry.future.set_result(TaskWaitResult(task=view, result=result, timed_out=False))

    def handle_cancel(self, request_id: Any) -> None:
        """按 JSON-RPC 请求号取消挂起的 task.wait。"""
        for task_id, entry in list(self._waits.items()):
            if entry.request_id != request_id:
                continue
            self._waits.pop(task_id, None)
            if entry.future.done():
                continue
            latest = self._ledger.task(task_id)
            if latest is None:
                entry.future.set_exception(HubError("任务不存在", code=ErrorCode.NOT_FOUND))
                continue
            result = self._ledger.result(task_id) if latest.state is TaskState.DONE else None
            entry.future.set_result(TaskWaitResult(task=self._task_view(latest), result=result, timed_out=True))

    def _remove_wait(self, task_id: int, entry: TaskWaitEntry) -> None:
        current = self._waits.get(task_id)
        if current is entry:
            self._waits.pop(task_id, None)

    def _task_view(self, task: Task) -> TaskView:
        events = self._ledger.events(task.task_id)
        return TaskView(task=task, last_events=events[-20:])

    async def stop(self) -> None:
        """关闭等待表；挂起的 task.wait 以 unavailable 结束。"""
        self._closing = True
        for entry in list(self._waits.values()):
            if not entry.future.done():
                entry.future.set_exception(HubError("hub 正在关闭", code=ErrorCode.UNAVAILABLE))
        self._waits.clear()

    def connection_closed(self, context: Any) -> None:
        """连接断开时清理该身份的挂起 task.wait。"""
        actor = getattr(context, "agent_id", None)
        if not isinstance(actor, str):
            return
        for task_id, entry in list(self._waits.items()):
            if entry.actor != actor:
                continue
            self._waits.pop(task_id, None)
            if not entry.future.done():
                entry.future.set_exception(HubError("MCP 连接已断开", code=ErrorCode.UNAVAILABLE))


def _pick_meta(params: dict[str, Any], meta: dict[str, Any], arguments: dict[str, Any], key: str) -> str | None:
    for source in (meta, params, arguments):
        value = source.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _require_str(raw: dict[str, Any], name: str, *, allow_empty: bool = False) -> str:
    value = raw.get(name)
    if not isinstance(value, str) or (not allow_empty and not value):
        raise _ToolFailure(f"{name} 必须是非空字符串", code=ErrorCode.INVALID_ARGUMENT)
    return value


def _require_positive_int(raw: dict[str, Any], name: str) -> int:
    value = raw.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _ToolFailure(f"{name} 必须是正整数", code=ErrorCode.INVALID_ARGUMENT)
    return value


def _is_ts(value: str) -> bool:
    from agent_hub.domain import is_valid_ts

    return is_valid_ts(value)


__all__ = [
    "C5_TOOLS",
    "TOOL_NAMES",
    "TOOL_SPECS",
    "McpToolSurface",
    "ToolContext",
    "ToolResultEnvelope",
]
