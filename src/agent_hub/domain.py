"""领域模型：与协议无关的纯数据与时间工具。

本模块不 import 项目内其他模块，也不 import 第三方库，保证可以被任何一层安全引用。
字段与枚举严格对应 ``docs/top_design.md`` 第 3–5 节。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum

# ---------------------------------------------------------------------------
# 枚举
# ---------------------------------------------------------------------------


class TaskState(StrEnum):
    """worker 子任务六态。"""

    QUEUED = "queued"
    RUNNING = "running"
    BLOCKED = "blocked"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_TASK_STATES: frozenset[TaskState] = frozenset({TaskState.DONE, TaskState.FAILED, TaskState.CANCELLED})
ACTIVE_TASK_STATES: frozenset[TaskState] = frozenset({TaskState.QUEUED, TaskState.RUNNING, TaskState.BLOCKED})


class AgentState(StrEnum):
    """worker 忙闲状态。"""

    IDLE = "idle"
    BUSY = "busy"
    OFFLINE = "offline"


class UserTaskState(StrEnum):
    """用户任务三态。"""

    OPEN = "open"
    DONE = "done"
    CANCELLED = "cancelled"


class DecisionSource(StrEnum):
    """决策来源，写审计用。"""

    RULE = "rule"
    LEAD = "lead"
    USER = "user"
    TIMEOUT = "timeout"


class PermissionDecision(StrEnum):
    """权限应答取值。"""

    ALLOW_ONCE = "allow_once"
    ALLOW_ALWAYS = "allow_always"
    REJECT = "reject"


class ErrorCode(StrEnum):
    """跨接口错误码。"""

    INVALID_ARGUMENT = "invalid_argument"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    DENIED = "denied"
    INTERNAL = "internal"


class StopReason(StrEnum):
    """一次 ACP 轮次结束的原因。"""

    END_TURN = "end_turn"
    MAX_TOKENS = "max_tokens"
    MAX_TURNS = "max_turns"
    CANCELLED = "cancelled"
    ERROR = "error"


class QuestionKind(StrEnum):
    """待决策类型。"""

    PERMISSION = "permission"
    ELICITATION = "elicitation"


class LeadTriggerKind(StrEnum):
    """worker 状态变化触发的种类。"""

    TASK_DONE = "task_done"
    TASK_FAILED = "task_failed"
    TASK_CANCELLED = "task_cancelled"
    AWAITING_DECISION = "awaiting_decision"


class AgentRole(StrEnum):
    """MCP 连接绑定身份的角色。"""

    LEAD = "lead"
    WORKER = "worker"


AUDIT_LAYERS: frozenset[str] = frozenset({"acp", "mcp", "sched", "ledger", "lead", "decision", "hub"})
AUDIT_DIRECTIONS: frozenset[str] = frozenset({"in", "out", "internal"})


# ---------------------------------------------------------------------------
# 时间：ISO 8601 UTC 毫秒字符串
# ---------------------------------------------------------------------------

_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def utc_now() -> datetime:
    """当前 UTC 时间（带时区）。"""
    return datetime.now(tz=UTC)


def format_ts(value: datetime) -> str:
    """把 datetime 格式化为 UTC 毫秒字符串。"""
    if value.tzinfo is None:
        raise ValueError("时间必须带时区")
    utc_value = value.astimezone(UTC)
    return utc_value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc_value.microsecond // 1000:03d}Z"


def utc_now_ts() -> str:
    """当前 UTC 毫秒时间字符串。"""
    return format_ts(utc_now())


def parse_ts(value: str) -> datetime:
    """解析并严格校验 ISO 8601 UTC 毫秒字符串。"""
    if not isinstance(value, str) or not _TS_RE.match(value):
        raise ValueError(f"时间格式非法：{value!r}")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError as exc:  # pragma: no cover - 正则已挡住大部分情况
        raise ValueError(f"时间格式非法：{value!r}") from exc
    if format_ts(parsed) != value:
        raise ValueError(f"时间格式非法：{value!r}")
    return parsed


def is_valid_ts(value: object) -> bool:
    """是否为合法的 UTC 毫秒时间字符串。"""
    if not isinstance(value, str):
        return False
    try:
        parse_ts(value)
    except ValueError:
        return False
    return True


def add_seconds_ts(value: str, seconds: float) -> str:
    """在 UTC 毫秒字符串上增加秒数。"""
    return format_ts(parse_ts(value) + timedelta(seconds=seconds))


def seconds_between(start: str, end: str) -> float:
    """end - start 的秒数。"""
    return (parse_ts(end) - parse_ts(start)).total_seconds()


def remaining_seconds(expires_at: str) -> int:
    """距离到期还剩的整秒数，向上取整且不小于 0。"""
    delta = (parse_ts(expires_at) - utc_now()).total_seconds()
    if delta <= 0:
        return 0
    return int(delta) + (1 if delta % 1 else 0)


def utc_after_seconds(seconds: float) -> str:
    """当前时间之后若干秒的 UTC 毫秒字符串。"""
    return format_ts(utc_now() + timedelta(seconds=seconds))


# ---------------------------------------------------------------------------
# 通用结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ErrorEnvelope:
    """跨接口的错误详情。"""

    code: ErrorCode
    message: str
    details: dict[str, str] | None = None


@dataclass(frozen=True, slots=True)
class Ack:
    """通用受理回执。"""

    ok: bool
    error: ErrorEnvelope | None = None


@dataclass(frozen=True, slots=True)
class RequestMeta:
    """每个跨部件请求都带的元信息。"""

    trace_id: str
    actor: str
    client_request_id: str | None = None


@dataclass(frozen=True, slots=True)
class WorkerProfile:
    """runtime 宿主预定义、只读提供的 worker 画像。"""

    name: str
    capabilities: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AgentDescriptor:
    """在册 worker session 的当前快照。"""

    agent_id: str
    profile: str
    role: str = "worker"
    capabilities: tuple[str, ...] = ()
    state: AgentState = AgentState.IDLE
    current_task: int | None = None
    session_id: str | None = None
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class AgentQuery:
    """查询 worker session 的条件。"""

    capability: str | None = None
    profile: str | None = None


@dataclass(frozen=True, slots=True)
class AgentPage:
    """agent.list 的返回。"""

    agents: tuple[AgentDescriptor, ...] = ()
    profiles: tuple[WorkerProfile, ...] = ()


@dataclass(frozen=True, slots=True)
class UserTask:
    """用户任务的根记录。"""

    user_task_id: int
    request: str
    state: UserTaskState = UserTaskState.OPEN
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class UserTaskReceipt:
    """user_task.open 的返回。"""

    user_task_id: int
    state: UserTaskState


@dataclass(frozen=True, slots=True)
class TaskSpec:
    """lead 派活时的任务描述。"""

    goal: str
    acceptance: str
    deadline: str
    worker: str
    capabilities: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Task:
    """账本里的 worker 子任务记录。"""

    task_id: int
    user_task_id: int
    spec: TaskSpec
    state: TaskState = TaskState.QUEUED
    assignee: str | None = None
    attempts: int = 0
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class TaskReceipt:
    """task.assign 的返回。"""

    task_id: int
    state: TaskState
    accepted: bool
    error: ErrorEnvelope | None = None


@dataclass(frozen=True, slots=True)
class TaskEvent:
    """一次状态变化记录。"""

    seq: int
    task_id: int
    from_state: TaskState | None
    to_state: TaskState
    cause: str
    at: str


@dataclass(frozen=True, slots=True)
class TaskResult:
    """worker 交结果。"""

    task_id: int
    summary: str
    refs: tuple[str, ...] = ()
    usage: dict[str, int] | None = None


@dataclass(frozen=True, slots=True)
class TaskView:
    """task.status 的返回。"""

    task: Task
    last_events: tuple[TaskEvent, ...] = ()


@dataclass(frozen=True, slots=True)
class TaskFilter:
    """task.list 的查询条件。"""

    state: TaskState | None = None
    worker: str | None = None
    user_task_id: int | None = None
    limit: int = 50
    cursor: str | None = None


@dataclass(frozen=True, slots=True)
class TaskListPage:
    """task.list 的返回。"""

    tasks: tuple[Task, ...] = ()
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class PermissionAsk:
    """worker 被拦时 hub 生成的问题。"""

    question_id: str
    task_id: int
    agent_id: str
    tool: str
    command: str | None = None
    paths: tuple[str, ...] = ()
    options: tuple[PermissionDecision, ...] = ()
    expires_at: str = ""


@dataclass(frozen=True, slots=True)
class ElicitationAsk:
    """worker 用 elicitation 索取信息时 hub 生成的问题。"""

    question_id: str
    task_id: int
    agent_id: str
    message: str
    schema: dict[str, object] = field(default_factory=dict)
    expires_at: str = ""


@dataclass(frozen=True, slots=True)
class PendingQuestion:
    """ask.pending 返回的一条待决策。"""

    kind: QuestionKind
    permission: PermissionAsk | None = None
    elicitation: ElicitationAsk | None = None
    remaining_s: int = 0


@dataclass(frozen=True, slots=True)
class PendingPage:
    """ask.pending 的返回。"""

    questions: tuple[PendingQuestion, ...] = ()


@dataclass(frozen=True, slots=True)
class DecisionAnswer:
    """lead 的答复请求体。"""

    question_id: str
    decision: PermissionDecision
    text: str
    source: DecisionSource


@dataclass(frozen=True, slots=True)
class AuditRecord:
    """一条审计记录。seq / prev_hash / hash / args_hash 由审计层覆盖。"""

    ts: str
    layer: str
    kind: str
    actor: str
    target: str
    direction: str
    result: str
    seq: int = 0
    schema_version: int = 1
    task_id: int | None = None
    user_task_id: int | None = None
    trace_id: str | None = None
    method: str | None = None
    args_hash: str | None = None
    args: dict[str, object] | None = None
    duration_ms: int | None = None
    prev_hash: str = ""
    hash: str = ""


@dataclass(frozen=True, slots=True)
class LeadTrigger:
    """lead_triggers 队列中的一条记录。"""

    seq: int
    user_task_id: int
    task_id: int
    kind: LeadTriggerKind
    at: str
    delivered_at: str | None = None


@dataclass(frozen=True, slots=True)
class LeadNotice:
    """ACP 客户端注入一条 lead 触发时携带的结构化消息。"""

    user_task_id: int
    task_id: int
    kind: LeadTriggerKind
    task_state: TaskState
    request: str
    result: TaskResult | None = None
    reason: str | None = None
    at: str = ""


@dataclass(frozen=True, slots=True)
class LeadDelivery:
    """notify_lead 的返回。"""

    status: str
    session_id: str | None = None
    error: ErrorEnvelope | None = None
    at: str = ""


@dataclass(frozen=True, slots=True)
class TaskWaitResult:
    """task.wait 的返回。"""

    task: TaskView
    result: TaskResult | None = None
    timed_out: bool = False


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    """dispatch 的返回。"""

    status: str
    task_id: int
    agent_id: str | None = None
    error: ErrorEnvelope | None = None
    reason: str | None = None
    retry_at: str | None = None


@dataclass(frozen=True, slots=True)
class RoundOutcome:
    """一次 worker 轮次结束的回调参数。"""

    task_id: int
    stop_reason: StopReason
    error: ErrorEnvelope | None = None
    round_id: str | None = None
    session_id: str | None = None
    trace_id: str | None = None
    finished_at: str | None = None


@dataclass(frozen=True, slots=True)
class PromptTicket:
    """prompt 提交成功后的回执。"""

    round_id: str
    task_id: int | None
    session_id: str
    started_at: str
    deadline_at: str


@dataclass(frozen=True, slots=True)
class SessionHandle:
    """一类 ACP 会话的句柄。"""

    session_id: str
    agent_id: str
    capabilities: tuple[str, ...] = ()


__all__ = [
    "ACTIVE_TASK_STATES",
    "AUDIT_DIRECTIONS",
    "AUDIT_LAYERS",
    "TERMINAL_TASK_STATES",
    "Ack",
    "AgentDescriptor",
    "AgentPage",
    "AgentQuery",
    "AgentRole",
    "AgentState",
    "AuditRecord",
    "DecisionAnswer",
    "DecisionSource",
    "DispatchOutcome",
    "ElicitationAsk",
    "ErrorCode",
    "ErrorEnvelope",
    "LeadDelivery",
    "LeadNotice",
    "LeadTrigger",
    "LeadTriggerKind",
    "PendingPage",
    "PendingQuestion",
    "PermissionAsk",
    "PermissionDecision",
    "PromptTicket",
    "QuestionKind",
    "RequestMeta",
    "RoundOutcome",
    "SessionHandle",
    "StopReason",
    "Task",
    "TaskEvent",
    "TaskFilter",
    "TaskListPage",
    "TaskReceipt",
    "TaskResult",
    "TaskSpec",
    "TaskState",
    "TaskView",
    "TaskWaitResult",
    "UserTask",
    "UserTaskReceipt",
    "UserTaskState",
    "WorkerProfile",
    "add_seconds_ts",
    "format_ts",
    "is_valid_ts",
    "parse_ts",
    "remaining_seconds",
    "seconds_between",
    "utc_after_seconds",
    "utc_now",
    "utc_now_ts",
]
