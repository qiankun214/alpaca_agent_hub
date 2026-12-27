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
# 标量类型别名（仅用于可读性，运行期就是内置类型）
# ---------------------------------------------------------------------------

UserTaskId = int
TaskId = int
AgentId = str
ProfileName = str
SessionId = str
WorkspacePath = str
QuestionId = str
TraceId = str
RoundId = str
Seq = int
Timestamp = str
Sha256 = str
Capability = str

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
    """一次 worker 轮次结束的原因。"""

    END_TURN = "end_turn"
    MAX_TOKENS = "max_tokens"
    MAX_TURNS = "max_turns"
    CANCELLED = "cancelled"
    ERROR = "error"


class QuestionKind(StrEnum):
    """待决策类型：权限与原生提问共用待决策记录。"""

    PERMISSION = "permission"
    QUESTION = "question"


class LeadTriggerKind(StrEnum):
    """worker 状态变化触发的种类。"""

    TASK_DONE = "task_done"
    TASK_FAILED = "task_failed"
    TASK_CANCELLED = "task_cancelled"
    AWAITING_DECISION = "awaiting_decision"


class RuntimeKind(StrEnum):
    """worker 与 lead 注入所属的运行时类型。"""

    DSH = "dsh"
    CLAUDE = "claude"


class AgentRole(StrEnum):
    """MCP 连接绑定身份的角色。"""

    LEAD = "lead"
    WORKER = "worker"


AUDIT_LAYERS: frozenset[str] = frozenset({"worker", "mcp", "sched", "ledger", "lead", "decision", "hub"})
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
    """hub 配置定义的 worker 画像（金标视图）。"""

    name: ProfileName
    runtime: RuntimeKind
    capabilities: tuple[Capability, ...] = ()
    tools: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AgentDescriptor:
    """在册 worker session 的当前快照。"""

    agent_id: AgentId
    profile: ProfileName
    runtime: RuntimeKind
    workspace: WorkspacePath
    updated_at: Timestamp
    role: str = "worker"
    capabilities: tuple[Capability, ...] = ()
    state: AgentState = AgentState.IDLE
    hibernated: bool = False
    current_task: TaskId | None = None
    session_id: SessionId | None = None


@dataclass(frozen=True, slots=True)
class AgentQuery:
    """查询 worker session 的条件。"""

    capability: Capability | None = None
    profile: ProfileName | None = None
    workspace: WorkspacePath | None = None
    state: AgentState | None = None
    hibernated: bool | None = None


@dataclass(frozen=True, slots=True)
class AgentPage:
    """agent.list 的返回。"""

    agents: tuple[AgentDescriptor, ...] = ()
    profiles: tuple[WorkerProfile, ...] = ()


@dataclass(frozen=True, slots=True)
class UserTask:
    """用户任务的根记录。"""

    user_task_id: UserTaskId
    request: str
    created_at: Timestamp
    updated_at: Timestamp
    state: UserTaskState = UserTaskState.OPEN


@dataclass(frozen=True, slots=True)
class UserTaskReceipt:
    """user_task.open 的返回。"""

    user_task_id: UserTaskId
    state: UserTaskState


@dataclass(frozen=True, slots=True)
class TaskSpec:
    """lead 派活时的任务描述。"""

    goal: str
    acceptance: str
    deadline: Timestamp
    workspace: WorkspacePath
    worker: str
    capabilities: tuple[Capability, ...] = ()


@dataclass(frozen=True, slots=True)
class Task:
    """账本里的 worker 子任务记录。"""

    task_id: TaskId
    user_task_id: UserTaskId
    spec: TaskSpec
    created_at: Timestamp
    updated_at: Timestamp
    state: TaskState = TaskState.QUEUED
    assignee: AgentId | None = None
    attempts: int = 0


@dataclass(frozen=True, slots=True)
class TaskReceipt:
    """task.assign 的返回。"""

    task_id: TaskId
    state: TaskState
    accepted: bool
    error: ErrorEnvelope | None = None


@dataclass(frozen=True, slots=True)
class TaskEvent:
    """一次状态变化记录。"""

    seq: Seq
    task_id: TaskId
    from_state: TaskState | None
    to_state: TaskState
    cause: str
    at: Timestamp


@dataclass(frozen=True, slots=True)
class TaskResult:
    """worker 交结果。"""

    task_id: TaskId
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
    worker: AgentId | None = None
    user_task_id: UserTaskId | None = None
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

    question_id: QuestionId
    task_id: TaskId
    agent_id: AgentId
    tool: str
    options: tuple[PermissionDecision, ...]
    expires_at: Timestamp
    command: str | None = None
    paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class QuestionOption:
    """原生提问中的一个可选项。"""

    label: str
    description: str | None = None
    preview: str | None = None


@dataclass(frozen=True, slots=True)
class QuestionItem:
    """原生提问中的一个问题项。"""

    id: str
    text: str
    header: str | None = None
    options: tuple[QuestionOption, ...] = ()
    multi_select: bool = False
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class QuestionAsk:
    """worker 使用运行时原生提问时 hub 生成的问题。"""

    question_id: QuestionId
    task_id: TaskId
    agent_id: AgentId
    questions: tuple[QuestionItem, ...]
    expires_at: Timestamp


@dataclass(frozen=True, slots=True)
class QuestionAnswer:
    """lead 对原生提问中一项的回答。"""

    id: str
    selected: tuple[str, ...] = ()
    custom: str | None = None


@dataclass(frozen=True, slots=True)
class PendingQuestion:
    """ask.pending 返回的一条待决策；权限与原生提问二选一。"""

    kind: QuestionKind
    remaining_s: int
    permission: PermissionAsk | None = None
    question: QuestionAsk | None = None


@dataclass(frozen=True, slots=True)
class PendingPage:
    """ask.pending 的返回。"""

    questions: tuple[PendingQuestion, ...] = ()


@dataclass(frozen=True, slots=True)
class DecisionAnswer:
    """lead 的答复请求体。"""

    question_id: QuestionId
    source: DecisionSource
    decision: PermissionDecision | None = None
    answers: tuple[QuestionAnswer, ...] = ()
    text: str = ""


@dataclass(frozen=True, slots=True)
class AuditRecord:
    """一条审计记录。seq / prev_hash / hash / args_hash 由审计层覆盖。"""

    ts: Timestamp
    layer: str
    kind: str
    actor: str
    target: str
    direction: str
    result: str
    seq: Seq = 0
    schema_version: int = 1
    task_id: TaskId | None = None
    user_task_id: UserTaskId | None = None
    trace_id: TraceId | None = None
    method: str | None = None
    args_hash: Sha256 | None = None
    args: dict[str, object] | None = None
    duration_ms: int | None = None
    prev_hash: Sha256 = ""
    hash: Sha256 = ""


@dataclass(frozen=True, slots=True)
class LeadTrigger:
    """lead_triggers 队列中的一条记录。"""

    seq: Seq
    user_task_id: UserTaskId
    task_id: TaskId
    kind: LeadTriggerKind
    at: Timestamp
    delivered_at: Timestamp | None = None


@dataclass(frozen=True, slots=True)
class LeadNotice:
    """调度核心交给 lead 注入适配器的结构化消息。"""

    user_task_id: UserTaskId
    task_id: TaskId
    trigger_seq: Seq
    kind: LeadTriggerKind
    task_state: TaskState
    request: str
    at: Timestamp
    result: TaskResult | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class LeadDelivery:
    """notify_lead 的返回：``status`` 只取 ``accepted`` 或 ``unavailable``。"""

    status: str
    at: Timestamp
    session_id: SessionId | None = None
    error: ErrorEnvelope | None = None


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
    task_id: TaskId
    agent_id: AgentId | None = None
    error: ErrorEnvelope | None = None
    reason: str | None = None
    retry_at: Timestamp | None = None


@dataclass(frozen=True, slots=True)
class RoundOutcome:
    """一次 worker 轮次结束的回调参数。"""

    agent_id: AgentId
    task_id: TaskId
    stop_reason: StopReason
    error: ErrorEnvelope | None = None
    round_id: RoundId | None = None
    session_id: SessionId | None = None
    trace_id: TraceId | None = None
    finished_at: Timestamp | None = None


@dataclass(frozen=True, slots=True)
class PromptTicket:
    """prompt 提交成功后的回执；提交成功不等于轮次完成。"""

    round_id: RoundId
    session_id: SessionId
    started_at: Timestamp
    deadline_at: Timestamp
    task_id: TaskId | None = None


@dataclass(frozen=True, slots=True)
class SessionHandle:
    """worker 适配器启动 / 恢复 worker 会话后的句柄。"""

    session_id: SessionId
    agent_id: AgentId
    runtime: RuntimeKind
    workspace: WorkspacePath


@dataclass(frozen=True, slots=True)
class LeadHello:
    """lead 注入插件连接 lead.sock 后发来的握手。"""

    runtime: RuntimeKind
    lead_id: str
    protocol_version: int = 1
    session_id: SessionId | None = None


@dataclass(frozen=True, slots=True)
class LeadInjection:
    """hub 的 lead 注入适配器发给插件的已渲染注入内容。"""

    text: str
    meta: dict[str, str] = field(default_factory=dict)


__all__ = [
    "ACTIVE_TASK_STATES",
    "AUDIT_DIRECTIONS",
    "AUDIT_LAYERS",
    "TERMINAL_TASK_STATES",
    "Ack",
    "AgentDescriptor",
    "AgentId",
    "AgentPage",
    "AgentQuery",
    "AgentRole",
    "AgentState",
    "AuditRecord",
    "Capability",
    "DecisionAnswer",
    "DecisionSource",
    "DispatchOutcome",
    "ErrorCode",
    "ErrorEnvelope",
    "LeadDelivery",
    "LeadHello",
    "LeadInjection",
    "LeadNotice",
    "LeadTrigger",
    "LeadTriggerKind",
    "PendingPage",
    "PendingQuestion",
    "PermissionAsk",
    "PermissionDecision",
    "ProfileName",
    "PromptTicket",
    "QuestionAnswer",
    "QuestionAsk",
    "QuestionId",
    "QuestionItem",
    "QuestionKind",
    "QuestionOption",
    "RequestMeta",
    "RoundId",
    "RoundOutcome",
    "RuntimeKind",
    "Seq",
    "SessionHandle",
    "SessionId",
    "Sha256",
    "StopReason",
    "Task",
    "TaskEvent",
    "TaskFilter",
    "TaskId",
    "TaskListPage",
    "TaskReceipt",
    "TaskResult",
    "TaskSpec",
    "TaskState",
    "TaskView",
    "TaskWaitResult",
    "Timestamp",
    "TraceId",
    "UserTask",
    "UserTaskId",
    "UserTaskReceipt",
    "UserTaskState",
    "WorkerProfile",
    "WorkspacePath",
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
