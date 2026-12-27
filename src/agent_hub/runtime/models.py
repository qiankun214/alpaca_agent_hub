"""运行期适配器内部数据结构。

跨部件类型沿用 ``agent_hub.domain``；这里只放适配器内部、不落库、不跨进程的状态。
字段口径对应 ``docs/design/runtime_adapters.md`` 4.7–4.13。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum

from agent_hub.domain import PermissionAsk, PermissionDecision, QuestionAnswer, QuestionAsk, QuestionKind


class QuestionState(StrEnum):
    """待决策记录内部状态。"""

    OPEN = "open"
    ANSWERED = "answered"
    TIMED_OUT = "timed_out"
    SESSION_CLOSED = "session_closed"


class PermissionTier(StrEnum):
    """一次权限请求的判定档位。"""

    RULE_ALLOW = "rule_allow"
    RULE_DENY = "rule_deny"
    LEAD_AUTONOMY = "lead_autonomy"
    USER_DECISION = "user_decision"


@dataclass(frozen=True, slots=True)
class PendingResolution:
    """待决策被回答、超时或关闭后返回给 SDK 适配器的结果。"""

    decision: PermissionDecision | None = None
    answers: tuple[QuestionAnswer, ...] = ()
    source: object | None = None
    timed_out: bool = False
    cancelled: bool = False


@dataclass(frozen=True, slots=True)
class CallArgumentCacheEntry:
    """DSH ``tool/call`` 事件参数缓存；用于给 ``approval/request`` 补入参。"""

    session_id: str
    call_id: str
    tool: str | None
    arguments: dict[str, object] | None
    observed_at: str


@dataclass(frozen=True, slots=True)
class AllowAlwaysEntry:
    """hub 内存中的 ``allow_always`` 记录。"""

    agent_id: str
    session_id: str
    key: str
    recorded_at: str


@dataclass(slots=True)
class RoundRecord:
    """一次在飞轮次的内部上下文。"""

    round_id: str
    session_id: str
    trace_id: str
    submitted_at: str
    deadline_at: str
    task_id: int | None = None
    submitted: bool = False
    done: object | None = None


@dataclass(slots=True)
class LiveWorker:
    """适配器内一条活跃 worker runtime 记录。"""

    agent_id: str
    session_id: str
    runtime: object
    profile: str
    workspace: str
    handle: object | None
    round: RoundRecord | None = None
    stopping: bool = False
    updated_at: str = ""
    round_seq: int = 0


@dataclass(slots=True)
class PendingQuestionRecord:
    """待决策表的内部记录；权限与原生提问共用一条记录。"""

    question_id: str
    kind: QuestionKind
    agent_id: str
    task_id: int
    session_id: str
    trace_id: str
    permission: PermissionAsk | None = None
    question: QuestionAsk | None = None
    tier: PermissionTier | None = None
    native_ref: object | None = None
    state: QuestionState = QuestionState.OPEN
    created_at: str = ""
    expires_at: str = ""
    answered_at: str | None = None
    decision: PermissionDecision | None = None
    decision_source: object | None = None
    text_hash: str | None = None
    text_len: int = 0
    future: asyncio.Future[PendingResolution] | None = None
    timer: object | None = None


@dataclass(frozen=True, slots=True)
class PermissionSubmission:
    """一次权限请求提交后的结果：规则档直接给决定，升级档给 future。"""

    question_id: str
    tier: PermissionTier
    decision: PermissionDecision | None = None
    source: object | None = None
    future: asyncio.Future[PendingResolution] | None = None
    pending: bool = False


@dataclass(frozen=True, slots=True)
class QuestionSubmission:
    """一次原生提问提交后的结果。"""

    question_id: str
    future: asyncio.Future[PendingResolution]
